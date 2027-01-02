//! `engine/ticket_voice.py`: say on the ticket itself what a person has to know: a question, that
//! work began, that it is done.
//!
//! The owner turns this on. A comment is sent once and never repeated when its fate is unknown. A
//! status is only a sign for people. When the factory moves a ticket, that is nobody's yes.

use super::{blind_checks, cut_off, signals, ticket_issue, ticket_prepare, ticket_start, work};
use crate::py;
use crate::pylib::casefold::casefold;
use crate::pylib::re::Regex;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, now, require};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;
use std::sync::LazyLock;

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(v, key)
}

fn get(v: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_default(v, key, &Value::Null)?.clone())
}

fn get_or(v: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_default(v, key, &default)?.clone())
}

fn truthy(v: &Value) -> bool {
    py::truthy(v)
}

fn eq(a: &Value, b: &Value) -> bool {
    py::eq(a, b)
}

fn is(v: &Value, x: &str) -> bool {
    v.as_str() == Some(x)
}

pub const KIND: &str = "ticket_voice";

/// `ticket_voice.STATES`.
const STATES: [&str; 3] = ["working", "person", "done"];
/// `ticket_voice.SWITCHES`.
const SWITCHES: [&str; 2] = ["ask", "open"];

/// `{"sync", "issue"} <= set(actions)`.
fn writes(actions: &Value) -> Result<bool, Error> {
    let items = py::iterate(actions)?;
    for x in &items {
        py::hashable(x)?;
    }
    Ok(["sync", "issue"]
        .iter()
        .all(|k| items.iter().any(|x| is(x, k))))
}

/// `ticket_voice.validate(c, project, rule, value)`.
pub fn validate(c: &Store, project: &Value, rule: &Value, value: &Value) -> Result<Value, Error> {
    let ok = match value {
        Value::Object(m) => {
            m.keys()
                .all(|k| SWITCHES.contains(&k.as_str()) || STATES.contains(&k.as_str()))
                && !m.is_empty()
                && m.get("ask").is_none_or(Value::is_boolean)
                && super::ticket_issue::valid(m.get("open").unwrap_or(&Value::Bool(false)))
                && STATES.iter().all(|k| match m.get(*k) {
                    None => true,
                    Some(Value::String(v)) => {
                        let n = py::len(py::strip(v));
                        0 < n && n <= 100
                    }
                    Some(_) => false,
                })
        }
        _ => false,
    };
    require(
        ok,
        "invalid_tell",
        "tell takes ask (true or false), open (true, false or private_lists) and the names for working, person and done.",
    )?;
    let mut out = Map::new();
    for (k, v) in value.as_object().into_iter().flatten() {
        let v = match (k.as_str(), v) {
            ("ask" | "open", v) => v.clone(),
            (_, Value::String(s)) => json!(py::strip(s)),
            (_, v) => v.clone(),
        };
        out.insert(k.clone(), v);
    }
    let names: Vec<String> = STATES
        .iter()
        .filter_map(|k| out.get(*k).and_then(Value::as_str).map(casefold))
        .collect();
    let mut taken = py::iterate(at(rule, "ready")?)?;
    taken.extend(py::iterate(at(rule, "hold")?)?);
    for x in &taken {
        py::hashable(x)?;
    }
    let distinct = names
        .iter()
        .enumerate()
        .all(|(i, n)| !names[..i].contains(n));
    let clash = names.iter().any(|n| taken.iter().any(|x| is(x, n)));
    require(distinct && !clash, "status_conflict", "")?;
    let mut writable = false;
    for r in c.all("route")? {
        if eq(at(&r, "project")?, project)
            && writes(at(&r, "actions")?)?
            && truthy(at(&r, "enabled")?)
        {
            writable = true;
            break;
        }
    }
    require(
        writable,
        "tracker_read_only",
        "This project's tracker connection may only read. Allow it to write issues first.",
    )?;
    // Taking this one off after a move would also take the ticket out of the factory's list.
    let mut labels = Vec::new();
    for r in c.all("route")? {
        if !eq(at(&r, "project")?, project) {
            continue;
        }
        let Some(app) = r.get("github_app").filter(|a| truthy(a)) else {
            continue;
        };
        let label = match c.get_value("github_app", app)? {
            Some(found) => found.get("label").cloned().unwrap_or(Value::Null),
            None => Value::Null,
        };
        labels.push(if truthy(&label) {
            casefold(
                label
                    .as_str()
                    .ok_or_else(|| Error::raised("AttributeError"))?,
            )
        } else {
            String::new()
        });
    }
    require(
        !labels.iter().any(|l| names.contains(l)),
        "status_conflict",
        "The GitHub App uses this label to tell which issues are the factory's. Choose another one for the status.",
    )?;
    Ok(Value::Object(out))
}

/// `ticket_voice.warnings(c, project, tell)`: connections that may sign in as a person, and lists
/// that nobody has vouched for.
///
/// Only a GitHub App is sure to have an account of its own.
pub fn warnings(c: &Store, project: &Value, tell: &Value) -> Result<Value, Error> {
    let asks = truthy(tell) && truthy(&get(tell, "ask")?);
    let mut routes = Vec::new();
    if asks {
        for r in c.all("route")? {
            if eq(at(&r, "project")?, project)
                && truthy(at(&r, "enabled")?)
                && !truthy(&get(&r, "github_app")?)
                && writes(at(&r, "actions")?)?
            {
                routes.push(at(&r, "id")?.clone());
            }
        }
        super::ticket_start::sort(&mut routes)?;
    }
    let mut found = Vec::new();
    if !routes.is_empty() {
        found.push(json!({"code": "account_may_be_a_person", "routes": routes, "meaning":
        "This connection signs in with a token. If the token belongs to a person, the factory's own comments are told \
         apart only by their mark, and whatever else posts with that token can answer as that person. Use a GitHub App \
         or an account that only the factory uses."}));
    }
    let lists = super::ticket_issue::unnamed(c, project, tell)?;
    if !lists.is_empty() {
        found.push(json!({"code": "list_not_named", "routes": lists, "meaning":
        "Nobody has said who can read these lists, so the factory opens no issue there. Name them under private_lists \
         if only people who may know of a security hole can read them."}));
    }
    Ok(Value::Array(found))
}

/// `_save(c, t, **fields)`.
pub fn save(c: &Store, t: &Value, fields: Map<String, Value>) -> Result<Value, Error> {
    let id = at(t, "id")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?
        .to_string();
    let mut row = c
        .get(KIND, &id)?
        .and_then(|r| r.as_object().cloned())
        .unwrap_or_default();
    row.insert("project".into(), at(t, "project")?.clone());
    row.extend(fields);
    c.put(KIND, &id, &row, None)
}

/// `unmoved(c, t, marks)`: whether it is where the factory put it last, or the factory never
/// moved it.
pub fn unmoved(c: &Store, t: &Value, marks: &[Value]) -> Result<bool, Error> {
    let row = c.get_id(KIND, at(t, "id")?)?.unwrap_or_else(py::dict);
    let status = get(&row, "status")?;
    if !truthy(&status) {
        return Ok(true);
    }
    let Value::String(status) = status else {
        return Err(Error::raised("AttributeError"));
    };
    let mut seen = Vec::new();
    for m in marks {
        let Value::String(m) = m else {
            return Err(Error::raised("AttributeError"));
        };
        seen.push(casefold(py::strip(m)));
    }
    Ok(seen.contains(&casefold(&status)))
}

/// `ticket_voice.summary(c, project)`.
pub fn summary(c: &Store, project: &Value) -> Result<Value, Error> {
    let mut rows = Vec::new();
    for r in c.all("ticket_voice")? {
        if eq(at(&r, "project")?, project) {
            rows.push(r);
        }
    }
    let mut waiting = 0;
    for r in &rows {
        let asked = get_or(r, "asked", json!({}))?;
        let questions = get(&asked, "questions")?;
        if !truthy(&questions) {
            continue;
        }
        for q in py::iterate(at(&asked, "questions")?)? {
            let row = c.get_id("question", &q)?.unwrap_or_else(py::dict);
            if is(&get(&row, "state")?, "pending") {
                waiting += 1;
                break;
            }
        }
    }
    let mut problems = Vec::new();
    for r in &rows {
        if truthy(&get(r, "problem")?) {
            problems.push(json!({"ticket": at(r, "id")?, "problem": at(r, "problem")?, "tries": at(r, "tries")?}));
        }
    }
    problems.truncate(20);
    Ok(json!({"waiting_for_an_answer": waiting, "problems": problems}))
}

const EACH: i64 = 5;
const WAIT: i64 = 300;
const LISTEN: i64 = 120;
const SETTLED: i64 = 300;
const CLOCKS: i64 = 120;
const REFUSED: &str = "The answer seems to hold a password or a key, so it was not taken. Please take it out of the comment, replace that \
password or key wherever it is used, and answer without it.";
const ELSEWHERE: &str = "This waits for a decision that the people who run the factory were asked for. There is nothing to do here.";
const STOPPED: &str = "An agent began with this and could not finish it (`{}`). Somebody who runs the factory has to look at it.";
const CUT_OFF: &str = "Work on this was cut off and does not go on by itself, because {}. Somebody who runs the factory has to look at it.";
const LOOKED: &str = "An agent made this change, and another agent found something wrong with it each time, so nothing went out. Somebody who runs the factory has to look at it. What was found is kept there.";
const UNSEEN: &str = "An agent made this change, and no other agent could see that as much is checked as before, so nothing went out. Somebody who runs the factory has to look at it.";
const CHECK: &str = "The change for this is ready, but a check of this project can never pass, whatever anybody changes (`{}`). Somebody who runs the factory has to correct that check. Then this goes on by itself.";
const APPROVAL: &str = "This needs a yes from the people who run the factory before work starts, because {}. There is nothing to do here.";
const BIG: [(&str, &str); 3] = [
    ("start_risk", "it could do harm if it goes wrong"),
    ("start_budget", "it is bigger than what may start by itself"),
    ("start_chain", "it came out of a long row of other tickets"),
];
const WORKING: [&str; 6] = [
    "planning",
    "implementing",
    "verifying",
    "integrating",
    "integrated",
    "observing",
];
const STUCK: &str = "An agent could not work out what to change here, or how to tell that it worked. Please describe the result you \
want and where it should show, in the text of this ticket.";
const SECRET: &str = "This ticket seems to hold a password or a key, so no agent reads it. Please take it out of the text and the \
comments, and replace that password or key wherever it is used.";
/// Words on the ticket would not help here. Only somebody with access to the factory can settle it.
const INSIDE: [&str; 3] = [
    "written_by_a_person",
    "approved_since",
    "question_cannot_be_sent",
];
const LOOK: &str = "This cannot go on by itself, because what was set for this ticket and its text do not go together (`{}`). Somebody \
who runs the factory has to look at it. There is nothing to do here.";
const TITLE: &str = "The title of this ticket looks as if it held a password or a key, so no agent reads the ticket. If it does hold one, \
please replace that password or key wherever it is used. In any case, write the title in other words.";
static MARK: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"mw-(?:comment-)?[0-9a-f]{64}"));
/// The tracker said no, and nothing was moved. Any other fault leaves open whether the ticket was
/// moved.
static NOT_MOVED: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"http_4(?!08|09|25|29)\d\d|unknown_status"));

/// `str.format` with one `{}`: Python's `str()` of the value.
fn format(template: &str, v: &Value) -> String {
    template.replacen("{}", &py::str(v), 1)
}

fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// `x.casefold()` of a value that must be a string.
fn folded(v: &Value) -> Result<String, Error> {
    v.as_str()
        .map(casefold)
        .ok_or_else(|| Error::raised("AttributeError"))
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn id_of(t: &Value) -> Result<String, Error> {
    Ok(text(at(t, "id")?)?.to_string())
}

fn record(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    Ok(c.get_id(kind, id)?.unwrap_or_else(py::dict))
}

fn fields<const N: usize>(pairs: [(&str, Value); N]) -> Map<String, Value> {
    pairs.into_iter().map(|(k, v)| (k.to_string(), v)).collect()
}

/// `c.put(KIND, id, data)` of a record made with `dict(row, ...)`.
fn put(c: &Store, id: &str, data: &Value) -> Result<Value, Error> {
    let data = data.as_object().ok_or_else(|| Error::raised("TypeError"))?;
    c.put(KIND, id, data, None)
}

fn one_of(v: &Value, names: &[&str]) -> bool {
    v.as_str().is_some_and(|x| names.contains(&x))
}

/// `now() + min(3600, WAIT * 2 ** min(tries, 5))`.
fn backoff(tries: &Value) -> Result<i64, Error> {
    let n = tries
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "a count of tries that is not an integer"))?;
    Ok(now() + 3600.min(WAIT * 2_i64.pow(n.clamp(0, 5) as u32)))
}

/// `e.code` for core.Error, "invalid_response" for the others caught.
fn code_of(e: &Error) -> String {
    if py::is_error(e) {
        e.code.clone()
    } else {
        "invalid_response".into()
    }
}

/// `placed(c, t, route, marks)`: whether the ticket is where the factory put it, or meant to. A
/// label stands beside the others, so it hides nothing. Once somebody moves it elsewhere, where it
/// is and where it goes next is their word.
pub fn placed(c: &Store, t: &Value, route: &Value, marks: &[Value]) -> Result<bool, Error> {
    let row = c.get_id(KIND, at(t, "id")?)?.unwrap_or_else(py::dict);
    if is(at(route, "provider")?, "github") {
        return Ok(false);
    }
    let has = |name: &Value| -> Result<bool, Error> {
        let folded = json!(folded(name)?);
        Ok(marks.iter().any(|m| eq(m, &folded)))
    };
    let moving = get(&row, "moving")?;
    if truthy(&moving) && has(&moving)? {
        // The reply was lost. Now it is clear that the move arrived.
        arrived(c, t, &moving, at(&row, "origin")?)?;
        return Ok(true);
    }
    let status = get(&row, "status")?;
    if truthy(&status) && has(&status)? {
        return Ok(true);
    }
    if truthy(&status) {
        // A move that failed is over as well. Otherwise it would later pass for the factory's.
        let cleared = py::merge(
            &row,
            json!({"status": null, "before": null, "moving": null}),
        );
        put(c, &id_of(t)?, &cleared)?;
    }
    Ok(false)
}

/// `_arrived(c, t, name, origin)`: remember where the ticket was before the factory first moved it.
fn arrived(c: &Store, t: &Value, name: &Value, origin: &Value) -> Result<Value, Error> {
    let row = record(c, KIND, at(t, "id")?)?;
    let status = get(&row, "status")?;
    let own = truthy(&status) && truthy(origin) && folded(&status)? == folded(origin)?;
    let before = if own {
        get(&row, "before")?
    } else {
        origin.clone()
    };
    save(
        c,
        t,
        fields([
            ("status", name.clone()),
            ("before", before),
            ("moving", Value::Null),
        ]),
    )
}

/// `_questions(c, t)`: every open question of this ticket, and those that may stand on it: what
/// the agent asked that fills it in.
fn questions(c: &Store, t: &Value) -> Result<(Vec<Value>, Vec<Value>), Error> {
    let id = at(t, "id")?;
    let mut found = Vec::new();
    for q in c.all("question")? {
        if is(at(&q, "state")?, "pending") && within(at(&q, "tickets")?, id)? {
            found.push(q);
        }
    }
    sort_by(&mut found, |q| Ok(at(q, "id")?.clone()))?;
    let fill = record(c, ticket_prepare::KIND, id)?;
    let mine = get_or(&fill, "asked", json!([]))?;
    let mut picked = Vec::new();
    for q in &found {
        if within(&mine, at(q, "id")?)? {
            picked.push(q.clone());
        }
    }
    Ok((found, picked))
}

/// Python `x in container`, raising where Python raises.
fn within(container: &Value, item: &Value) -> Result<bool, Error> {
    py::within(container, item)
}

/// `sorted(items, key=key)` with Python's comparisons.
fn sort_by(items: &mut [Value], key: impl Fn(&Value) -> Result<Value, Error>) -> Result<(), Error> {
    let mut keyed = Vec::new();
    for x in items.iter() {
        keyed.push((key(x)?, x.clone()));
    }
    let mut bad = false;
    keyed.sort_by(|a, b| {
        py::cmp(&a.0, &b.0).unwrap_or_else(|| {
            bad = true;
            Ordering::Equal
        })
    });
    if bad {
        return Err(Error::raised("TypeError"));
    }
    for (slot, (_, x)) in items.iter_mut().zip(keyed) {
        *slot = x;
    }
    Ok(())
}

/// `_given_up(c, t)`: why no agent will try this ticket again as it is. A fault that can still
/// pass is no reason to bother anybody.
fn given_up(c: &Store, t: &Value) -> Result<Value, Error> {
    let row = record(c, ticket_prepare::KIND, at(t, "id")?)?;
    let last = is(&get(&row, "state")?, "failed")
        && (truthy(&get(&row, "key")?) || py::le(&json!(ticket_prepare::RUNS), at(&row, "runs")?)?);
    if last && eq(at(&row, "text")?, &json!(ticket_start::text(t)?)) && !truthy(&get(t, "attempt")?)
    {
        return Ok(at(&row, "why")?.clone());
    }
    Ok(Value::Null)
}

/// `_too_big(c, t)`: only the owner can start this one. Whose ticket it is, or how old, is no news
/// for the people on it.
fn too_big(c: &Store, t: &Value) -> Result<Option<&'static str>, Error> {
    if truthy(&get(t, "authorized")?)
        || truthy(&get(t, "attempt")?)
        || !one_of(at(t, "state")?, work::CLAIMABLE)
    {
        return Ok(None);
    }
    let p = c.need_id("project", at(t, "project")?)?;
    for r in ticket_start::reasons(c, &p, t, false, None, None)? {
        if let Some((_, said)) = BIG.iter().find(|(k, _)| *k == r) {
            return Ok(Some(said));
        }
    }
    Ok(None)
}

/// `_stopped(c, t)`: work that ended without a result, and nothing took it up again or will: its
/// tries are used up.
fn stopped(c: &Store, t: &Value) -> Result<bool, Error> {
    let last_attempt = get(t, "last_attempt")?;
    let key = if truthy(&last_attempt) {
        last_attempt
    } else {
        json!("")
    };
    let last = record(c, "attempt", &key)?;
    let state = at(t, "state")?;
    let over = is(state, "suspended")
        || one_of(state, work::CLAIMABLE)
            && py::le(&get_or(t, "max_attempts", json!(4))?, &work::counted(t)?)?;
    if !over || truthy(&get(t, "attempt")?) {
        return Ok(false);
    }
    let ended = get_or(&last, "ended", json!(now()))?;
    Ok(py::le(&py::add(&ended, &json!(SETTLED))?, &json!(now()))? && !cut_off::ending(c, t)?)
}

/// `_dropped(t)`: nobody waits for this any more. The factory says nothing new and only takes its
/// own sign back.
fn dropped(t: &Value) -> Result<bool, Error> {
    let state = at(t, "state")?;
    Ok(one_of(state, &["cancelled", "rejected", "superseded"])
        || !is(state, "completed") && truthy(&get(t, "external_closed")?))
}

fn wanted(
    c: &Store,
    t: &Value,
    rule: &Value,
    row: &Value,
    open_questions: &[Value],
) -> Result<Option<&'static str>, Error> {
    if dropped(t)? {
        return Ok(None);
    }
    if is(at(t, "state")?, "completed") {
        // What was finished before the owner turned this on is no news.
        let last_attempt = get(t, "last_attempt")?;
        let key = if truthy(&last_attempt) {
            last_attempt
        } else {
            json!("")
        };
        let ended = get_or(&record(c, "attempt", &key)?, "ended", json!(0))?;
        let done = truthy(&get(row, "wanted")?) || py::le(at(rule, "tell_since")?, &ended)?;
        return Ok(done.then_some("done"));
    }
    if !open_questions.is_empty()
        || truthy(&given_up(c, t)?)
        || stopped(c, t)?
        || too_big(c, t)?.is_some()
    {
        return Ok(Some("person"));
    }
    let working = truthy(&get(t, "attempt")?) || one_of(at(t, "state")?, &WORKING);
    Ok(working.then_some("working"))
}

/// `{"sync", "issue"} <= set(route.get("actions", ()))`.
fn writable(route: &Value) -> Result<bool, Error> {
    writes(&get_or(route, "actions", json!([]))?)
}

/// `schedule(c)`: a few steps for each pass, for those first that waited longest. One ticket that
/// fails never holds up another.
pub fn schedule(c: &mut Store) -> Result<(), Error> {
    let system = c.need("system", "instance")?;
    if !truthy(at(&system, "autonomous")?) || truthy(at(&system, "paused")?) {
        return Ok(());
    }
    let mut left = EACH;
    let mut rules: Vec<(Value, Value)> = Vec::new();
    for r in c.all(ticket_start::KIND)? {
        if truthy(&get(&r, "tell")?) && !is(at(&r, "tickets")?, "ask") {
            let project = at(&r, "project")?.clone();
            py::hashable(&project)?;
            match rules.iter_mut().find(|(p, _)| eq(p, &project)) {
                Some(slot) => slot.1 = r,
                None => rules.push((project, r)),
            }
        }
    }
    let rule_of = |project: &Value| rules.iter().find(|(p, _)| eq(p, project)).map(|(_, r)| r);
    let mut due = Vec::new();
    if !rules.is_empty() {
        for t in c.all("ticket")? {
            let project = at(&t, "project")?;
            py::hashable(project)?;
            let Some(rule) = rule_of(project) else {
                continue;
            };
            if truthy(&get(&t, "external")?) || ticket_issue::missing(&t, rule)? {
                let row = record(c, KIND, at(&t, "id")?)?;
                let when = get_or(&row, "next", at(&t, "created")?.clone())?;
                if py::le(&when, &json!(now()))? {
                    due.push(json!([when, at(&t, "id")?]));
                }
            }
        }
    }
    sort_by(&mut due, |x| Ok(x.clone()))?;
    for pair in due {
        if left <= 0 {
            return Ok(());
        }
        let key = pair[1].clone();
        let t = c.need_id("ticket", &key)?;
        let link = ticket_start::link(c, &t)?;
        let via = get(&link, "route")?;
        let via = if truthy(&via) { via } else { json!("") };
        let route = record(c, "route", &via)?;
        let external = truthy(&get(&t, "external")?);
        if external
            && (!truthy(&get(&route, "enabled")?)
                || !writable(&route)?
                || truthy(&get(&t, "external_closed")?) && !is(at(&route, "provider")?, "github"))
        {
            continue;
        }
        if ticket_start::held(c, &t)? {
            // A person said not now. The ticket stays where it is. What there is to say comes
            // after the hold.
            let row = record(c, KIND, &key)?;
            if truthy(&get(&row, "wanted")?) {
                put(c, text(&key)?, &py::merge(&row, json!({"wanted": null})))?;
            }
            continue;
        }
        let rule = rule_of(at(&t, "project")?)
            .ok_or_else(|| Error::raised("KeyError"))?
            .clone();
        let done = if external {
            one(c, &t, &rule, &route)
        } else {
            ticket_issue::open_one(c, &t)
        };
        match done {
            Ok(used) => left -= used,
            Err(e)
                if py::is_error(&e)
                    || ["KeyError", "TypeError", "ValueError"]
                        .iter()
                        .any(|cls| py::raised(&e, cls)) =>
            {
                left -= 1;
                let row = record(c, KIND, &key)?;
                let tries = py::add(&get_or(&row, "tries", json!(0))?, &json!(1))?;
                let next = backoff(&tries)?;
                let data = py::merge(
                    &row,
                    json!({"project": at(&t, "project")?, "problem": code_of(&e), "tries": tries,
                           "next": next}),
                );
                put(c, text(&key)?, &data)?;
            }
            Err(e) => return Err(e),
        }
    }
    Ok(())
}

/// `_one(c, t, rule, route)`: listen first, then speak, then move. Returns how many steps used the
/// network.
fn one(c: &mut Store, t: &Value, rule: &Value, route: &Value) -> Result<i64, Error> {
    let mut used = 0;
    let external = text(at(t, "external")?)?;
    let key = external
        .split_once('/')
        .map(|(_, k)| k.to_string())
        .ok_or_else(|| Error::raised("IndexError"))?;
    let tell = at(rule, "tell")?.clone();
    let mut row = record(c, KIND, at(t, "id")?)?;
    let (mut pending, mut mine) = questions(c, t)?;
    let asks = truthy(&get(&tell, "ask")?);
    if asks && !dropped(t)? {
        let asked = get_or(&get_or(&row, "asked", json!({}))?, "questions", json!({}))?;
        let mut heard = Vec::new();
        for q in &mine {
            let said = get(&asked, text(at(q, "id")?)?)?;
            if eq(&said, &json!(dig(at(q, "question")?)?)) {
                heard.push(q.clone());
            }
        }
        if !heard.is_empty() {
            let read = signals::read_ticket(c, route, &key)?;
            let comments = py::iterate(at(&read, "comments")?)?;
            used += 1 + comments.len() as i64 / 100; // The tracker gives a hundred at a time.
            if listen(c, t, route, &key, &row, &heard, &comments)? {
                (pending, mine) = questions(c, t)?;
            }
            row = save(c, t, fields([("next", json!(now() + LISTEN))]))?;
        }
    }
    let wanted = wanted(c, t, rule, &row, &pending)?;
    if asks && wanted == Some("person") {
        let (body, questions) = said(c, t, &pending, &mine)?;
        let asked = get_or(&get_or(&row, "asked", json!({}))?, "questions", json!({}))?;
        let mut new = false;
        for (k, v) in &questions {
            if !eq(&get(&asked, k)?, v) {
                new = true;
            }
        }
        let named = if questions.is_empty() {
            json!([body, ticket_start::text(t)?, get(t, "last_attempt")?])
        } else {
            Value::Object(questions.clone())
        };
        let name = dig(&json!([at(t, "id")?, named]))?;
        if new || questions.is_empty() && !eq(&get(&row, "note")?, &json!(name)) {
            used += 1;
            // Kept before it is sent. After a crash it still says from when on a comment can be
            // the question. What is sent again is what was sent first, although the title may
            // have changed since.
            let asking = get(&row, "asking")?;
            let began = if truthy(&asking) { asking } else { json!({}) };
            let began = if eq(&get(&began, "name")?, &json!(name)) {
                let mut m = Map::new();
                m.insert("body".into(), json!(body));
                for (k, v) in began
                    .as_object()
                    .ok_or_else(|| Error::raised("TypeError"))?
                {
                    m.insert(k.clone(), v.clone());
                }
                Value::Object(m)
            } else {
                json!({"name": name, "at": now(), "body": body})
            };
            save(c, t, fields([("asking", began.clone())]))?;
            c.checkpoint()?;
            let sent = comment(c, route, &key, &name, at(&began, "body")?)?;
            let mut done = fields([
                ("tries", json!(0)),
                ("problem", Value::Null),
                ("asking", Value::Null),
            ]);
            if questions.is_empty() {
                done.insert("note".into(), json!(name));
            } else {
                let asked = py::merge(
                    &sent,
                    json!({"name": name, "questions": questions, "at": at(&began, "at")?}),
                );
                done.insert("asked".into(), asked);
            }
            row = save(c, t, done)?;
        }
    }
    // Without a wish of its own the factory only takes back "needs a person", and every sign when
    // the work is dropped. It does not argue with somebody who moved the ticket: it speaks up
    // again when something new happened.
    let mut status = get(&row, "status")?;
    let github = is(at(route, "provider")?, "github");
    if truthy(&get(&row, "moving")?) && wanted.is_none() && !truthy(&status) {
        if !github {
            return Ok(used); // The next read of the tracker shows whether the ticket was moved.
        }
        status = at(&row, "moving")?.clone();
    }
    let back = wanted.is_none()
        && truthy(&status)
        && (eq(&status, &get(&tell, "person")?)
            || dropped(t)? && eq(&status, &get(&tell, "working")?));
    let name = match wanted {
        Some(w) => Some(get(&tell, w)?),
        None if back => Some(if github {
            json!("")
        } else {
            get(&row, "before")?
        }),
        None => None,
    };
    // `name` is None in Python both when nothing is wanted and when `tell` names nothing.
    let name = name.unwrap_or(Value::Null);
    let wanted_value = wanted.map_or(Value::Null, |w| json!(w));
    let news = !eq(&wanted_value, &get(&row, "wanted")?)
        || truthy(&get(&row, "moving")?)
        || truthy(&status) && truthy(&name) && !eq(&name, &status);
    if !news || py::lt(&json!(now()), &get_or(&row, "move_after", json!(0))?)? {
        return Ok(used);
    }
    if wanted == Some("done")
        && truthy(&get(t, "own_issue")?)
        && github
        && !truthy(&get(t, "external_closed")?)
    {
        used += 1;
        ticket_issue::close(c, route, &key)?;
    }
    if !name.is_null() && !eq(&name, &status) && (truthy(&name) || truthy(&status)) {
        used += 1;
        match move_to(c, t, route, &key, &name, at(rule, "hold")?) {
            Ok(true) => {}
            Ok(false) => {
                save(c, t, fields([("next", json!(now() + LISTEN))]))?;
                return Ok(used);
            }
            Err(e)
                if py::is_error(&e)
                    || ["KeyError", "TypeError"]
                        .iter()
                        .any(|cls| py::raised(&e, cls)) =>
            {
                // A status that does not work must not delay an answer.
                let tries = py::add(&get_or(&row, "tries", json!(0))?, &json!(1))?;
                let after = backoff(&tries)?;
                save(
                    c,
                    t,
                    fields([
                        ("problem", json!(code_of(&e))),
                        ("tries", tries),
                        ("move_after", json!(after)),
                    ]),
                )?;
                return Ok(used);
            }
            Err(e) => return Err(e),
        }
    }
    if truthy(&row) || wanted.is_some() {
        save(
            c,
            t,
            fields([
                ("wanted", wanted_value),
                ("tries", json!(0)),
                ("problem", Value::Null),
                ("move_after", json!(0)),
            ]),
        )?;
    }
    Ok(used)
}

/// `_text(c, t, pending, mine)`: what a person has to know, and which questions it holds.
fn said(
    c: &Store,
    t: &Value,
    pending: &[Value],
    mine: &[Value],
) -> Result<(String, Map<String, Value>), Error> {
    if !mine.is_empty() {
        // An agent's words call nobody by name.
        // One line for each: an option on a line of its own would look like a copy when somebody
        // answers with it.
        let title: String = text(at(t, "title")?)?.chars().take(80).collect();
        let lead = format!("{title}: ");
        let mut rows = Vec::new();
        let mut questions = Map::new();
        for q in mine {
            let question = text(at(q, "question")?)?;
            let rest = question.strip_prefix(lead.as_str()).unwrap_or(question);
            let lines: Vec<&str> = py::splitlines(rest)
                .into_iter()
                .map(py::strip)
                .filter(|l| !l.is_empty())
                .collect();
            rows.push(lines.join(" / ").replace('@', "@\u{200b}"));
            questions.insert(
                text(at(q, "id")?)?.to_string(),
                json!(dig(at(q, "question")?)?),
            );
        }
        let lead = if rows.len() == 1 {
            "Before work can start, one decision is needed:".to_string()
        } else {
            format!(
                "Before work can start, {} decisions are needed:",
                rows.len()
            )
        };
        let mut out = vec![lead, String::new()];
        for (n, row) in rows.iter().enumerate() {
            out.push(format!("{}. {row}", n + 1));
        }
        out.push(String::new());
        out.push("Please answer in a comment here. \"As recommended\" is enough.".into());
        return Ok((out.join("\n"), questions));
    }
    if !pending.is_empty() {
        return Ok((ELSEWHERE.into(), Map::new()));
    }
    let why = given_up(c, t)?;
    if truthy(&why) {
        if !within(&why, &json!("credential"))? {
            let words = if within(&json!(INSIDE), &why)? {
                format(LOOK, &why)
            } else {
                STUCK.into()
            };
            return Ok((words, Map::new()));
        }
        let title = at(t, "title")?;
        let words = if signals::stands_in(title) && !is(title, signals::NO_TITLE) {
            TITLE
        } else {
            SECRET
        };
        return Ok((words.into(), Map::new()));
    }
    if stopped(c, t)? {
        if is(at(t, "cause")?, blind_checks::CAUSE) {
            let rows = blind_checks::held(c, t)?;
            if !rows.is_empty() {
                let names: Vec<String> = rows.iter().map(|row| py::str(&row["check"])).collect();
                return Ok((format(CHECK, &json!(names.join("`, `"))), Map::new()));
            }
        }
        if is(at(t, "cause")?, "second_look") {
            return Ok((LOOKED.into(), Map::new()));
        }
        if is(at(t, "cause")?, "look_required") {
            return Ok((UNSEEN.into(), Map::new()));
        }
        let words = match cut_off::why(c, t)? {
            Some(cut) => format(CUT_OFF, &json!(cut_off::meaning(cut))),
            None => format(STOPPED, at(t, "cause")?),
        };
        return Ok((words, Map::new()));
    }
    let big = too_big(c, t)?.map_or(Value::Null, |b| json!(b));
    Ok((format(APPROVAL, &big), Map::new()))
}

/// `_comment(c, route, key, name, body)`.
fn comment(
    c: &mut Store,
    route: &Value,
    key: &str,
    name: &str,
    body: &Value,
) -> Result<Value, Error> {
    let app = get(route, "github_app")?;
    if truthy(&app) {
        let number = crate::pylib::http_client::py_int(key)
            .and_then(|n| i64::try_from(n).ok())
            .ok_or_else(|| Error::raised("ValueError"))?;
        let args = json!({"id": app, "number": number, "key": name, "body": body});
        let mut done = crate::call(c, "github.comment", &args)?;
        if !is(&get(&done, "state")?, "confirmed") {
            let plan = get(&done, "plan_sha256")?;
            let approve = if truthy(&plan) {
                plan
            } else {
                at(&done, "approval")?.clone()
            };
            done = crate::call(
                c,
                "github.comment",
                &py::merge(&args, json!({"approve": approve})),
            )?;
        }
        let receipt = get(&done, "receipt")?;
        let said = if truthy(&receipt) {
            json!(py::str(at(&receipt, "comment")?))
        } else {
            Value::Null
        };
        let mark = format!("mw-comment-{}", text(at(&done, "id")?)?);
        return Ok(json!({"state": at(&done, "state")?, "mark": mark, "comment": said}));
    }
    let sent = signals::send(
        c,
        route,
        &json!("comment"),
        &json!(name),
        &json!({"ticket": key, "text": body}),
        None,
    )?;
    // The tracker refused it and nothing was written. It goes out again later.
    let reason = get(&sent, "reason")?;
    let why = if truthy(&reason) {
        text(&reason)?.to_string()
    } else {
        "comment_not_sent".into()
    };
    require(!is(at(&sent, "state")?, "retry"), &why, "")?;
    let receipt = get(&sent, "receipt")?;
    let said = if truthy(&receipt) {
        json!(py::str(&receipt))
    } else {
        Value::Null
    };
    let mark = format!("mw-{}", text(at(&sent, "id")?)?);
    Ok(json!({"state": at(&sent, "state")?, "mark": mark, "comment": said}))
}

/// `_listen(c, t, route, key, row, asked, comments)`: an answer is what somebody on the team wrote
/// below the question, in their own words. It is taken once.
fn listen(
    c: &mut Store,
    t: &Value,
    route: &Value,
    key: &str,
    row: &Value,
    asked: &[Value],
    comments: &[Value],
) -> Result<bool, Error> {
    let question_row = at(row, "asked")?;
    let mut place = None;
    for (n, note) in comments.iter().enumerate() {
        if asks(note, question_row)? {
            place = Some(n);
            break;
        }
    }
    // Somebody removed or changed it. The question is still in the factory and in chat.
    let Some(place) = place else {
        return Err(Error::new("question_not_on_ticket", ""));
    };
    let question: Vec<&str> = py::splitlines(text(at(&comments[place], "text")?)?)
        .into_iter()
        .map(py::strip)
        .collect();
    let mark = text(at(question_row, "mark")?)?;
    let mut heard = Vec::new();
    for note in &comments[place + 1..] {
        if truthy(at(note, "outside")?) {
            continue;
        }
        let said = text(at(note, "text")?)?;
        if factorys(said, mark) {
            continue;
        }
        let words = own_words(said, &question);
        if !words.is_empty() {
            heard.push((at(note, "by")?.clone(), words));
        }
    }
    let kept: Vec<&(Value, String)> = heard.iter().filter(|(_, w)| fit(w)).collect();
    let asked_name = at(question_row, "name")?;
    if kept.is_empty() {
        if !heard.is_empty() && !eq(&get(row, "refused")?, asked_name) {
            let name = dig(&json!([asked_name, "refused"]))?;
            comment(c, route, key, &name, &json!(REFUSED))?;
            save(c, t, fields([("refused", asked_name.clone())]))?;
        }
        return Ok(false);
    }
    let joined = kept
        .iter()
        .map(|(_, w)| w.as_str())
        .collect::<Vec<_>>()
        .join("\n");
    let answer = signals::clean(&json!(joined.chars().take(4000).collect::<String>()), 2000)?;
    let mut people: Vec<Value> = Vec::new();
    for (who, _) in &kept {
        if truthy(who) {
            py::hashable(who)?;
            if !people.iter().any(|p| eq(p, who)) {
                people.push(who.clone());
            }
        }
    }
    sort_by(&mut people, |p| Ok(p.clone()))?;
    save(
        c,
        t,
        fields([(
            "answered",
            json!({"name": asked_name, "by": people, "at": now()}),
        )]),
    )?;
    let mut names = Vec::new();
    for p in &people {
        names.push(text(p)?.to_string());
    }
    let rationale = format!(
        "Comment on {} by {}",
        text(at(t, "external")?)?,
        names.join(", ")
    );
    for q in asked {
        let mut answers = Map::new();
        for f in py::iterate(at(q, "fields")?)? {
            py::hashable(&f)?;
            answers.insert(text(&f)?.to_string(), json!(answer));
        }
        let args = json!({"question": at(q, "id")?, "expected": at(q, "rev")?, "answer": answers,
                          "respondent_kind": "human", "rationale": rationale});
        crate::call(c, "decision.answer", &args)?;
    }
    Ok(true)
}

/// `_asks(note, asked)`: whether this comment is the question. The tracker's number for it says
/// so.
///
/// When that reply was lost, it is the first one with the mark that is not older than the
/// question. Nobody could know the mark before, but an old comment can be changed later.
fn asks(note: &Value, asked: &Value) -> Result<bool, Error> {
    if !within(at(note, "text")?, at(asked, "mark")?)? {
        return Ok(false);
    }
    let comment = get(asked, "comment")?;
    if truthy(&comment) {
        return Ok(eq(at(note, "id")?, &comment));
    }
    let when = text(at(note, "at")?)?;
    let micros = match super::metric_ci::fromisoformat(when) {
        Ok(Some(us)) => us,
        // A time without a zone is read in the local one.
        Ok(None) => return Err(Error::new(FALLBACK, "a comment time without a zone")),
        Err(()) => return Err(Error::raised("ValueError")),
    };
    let since = py::sub(at(asked, "at")?, &json!(CLOCKS))?;
    py::le(&since, &json!(micros as f64 / 1e6))
}

/// `_fit(words)`.
fn fit(words: &str) -> bool {
    let head: String = words.chars().take(4000).collect();
    signals::clean(&json!(head), 500).is_ok()
        && !super::delivery_checks::SECRET.is_match(words.as_bytes())
}

/// `_factorys(text, mark)`: another comment of the factory. With a person's token it seems to be
/// from that person.
fn factorys(said: &str, mark: &str) -> bool {
    py::splitlines(said)
        .into_iter()
        .filter(|line| !lstrip(line).starts_with('>'))
        .any(|line| MARK.findall(line).into_iter().any(|m| m != mark))
}

fn lstrip(s: &str) -> &str {
    s.trim_start_matches(py::isspace)
}

/// `_own_words(text, question)`: without what was quoted or copied from the question.
fn own_words(said: &str, question: &[&str]) -> String {
    let kept: Vec<&str> = py::splitlines(said)
        .into_iter()
        .filter(|line| {
            let bare = py::strip(line);
            !bare.is_empty()
                && !lstrip(line).starts_with('>')
                && !question.contains(&bare)
                && !MARK.is_match(line)
        })
        .collect();
    py::strip(&kept.join("\n")).to_string()
}

/// How `_ways` gets the ticket to the other status.
enum Go {
    /// Linear: the ID of the state.
    Linear(Value),
    /// Jira: a transition, found when it is taken.
    Jira,
}

fn http(
    c: &mut Store,
    r: &Value,
    path: &str,
    body: Option<&Value>,
    method: Option<&str>,
) -> Result<Value, Error> {
    signals::http(c, r, path, body, None, method).map_err(|f| f.error)
}

/// `_move(c, t, r, key, name, hold)`: give the ticket a status by its name. The wish is saved
/// first: when the answer is lost, the move is still ours.
///
/// False when a person put it on hold or closed it a moment ago. Then it stays there.
fn move_to(
    c: &mut Store,
    t: &Value,
    r: &Value,
    key: &str,
    name: &Value,
    hold: &Value,
) -> Result<bool, Error> {
    let row = record(c, KIND, at(t, "id")?)?;
    let again = eq(&get(&row, "moving")?, name);
    if is(at(r, "provider")?, "github") {
        // Every label of ours that can still be there, also one whose reply was lost. Only these
        // may be taken off.
        let before = get(&row, "leaving")?;
        let mut labels: Vec<Value> = if truthy(&before) {
            py::iterate(&before)?
        } else {
            Vec::new()
        };
        labels.push(get(&row, "status")?);
        labels.push(get(&row, "moving")?);
        let mut leaving: Vec<Value> = Vec::new();
        for l in labels {
            py::hashable(&l)?;
            if l.is_null() || is(&l, "") || eq(&l, name) || leaving.iter().any(|x| eq(x, &l)) {
                continue;
            }
            leaving.push(l);
        }
        sort_by(&mut leaving, |l| Ok(l.clone()))?;
        save(
            c,
            t,
            fields([("moving", name.clone()), ("leaving", json!(leaving))]),
        )?;
        c.checkpoint()?;
        let number =
            crate::pylib::http_client::py_int(key).ok_or_else(|| Error::raised("ValueError"))?;
        let base = format!(
            "/repos/{}/issues/{number}/labels",
            py::str(at(r, "target")?)
        );
        if truthy(name) {
            http(c, r, &base, Some(&json!({"labels": [name]})), None)?;
        }
        for label in &leaving {
            let path = format!("{base}/{}", signals::quote(label));
            match http(c, r, &path, None, Some("DELETE")) {
                Ok(_) => {}
                // Somebody took it off already.
                Err(e) if py::is_error(&e) => require(e.code == "http_404", &e.code.clone(), "")?,
                Err(e) => return Err(e),
            }
        }
        save(
            c,
            t,
            fields([
                ("status", name.clone()),
                ("moving", Value::Null),
                ("leaving", json!([])),
            ]),
        )?;
        return Ok(true);
    }
    let (current, closed, go) = ways(c, r, key, name)?;
    let there = folded(&current)? == folded(name)?;
    let began = truthy(&get(t, "own_issue")?)
        && unmoved(c, t, std::slice::from_ref(&current))?
        && (truthy(&get(&row, "status")?) || {
            let seen = get_or(&ticket_start::link(c, t)?, "seen", json!({}))?;
            within(
                &get_or(&seen, "free", json!([]))?,
                &json!(folded(&current)?),
            )?
        });
    if closed && !there || within(hold, &json!(folded(&current)?))? && !began {
        return Ok(false);
    }
    if again && !there && !eq(&current, at(&row, "origin")?) {
        // Somebody else moved it in the meantime.
        save(
            c,
            t,
            fields([
                ("status", Value::Null),
                ("before", Value::Null),
                ("moving", Value::Null),
            ]),
        )?;
        return Ok(true);
    }
    let origin = if again {
        at(&row, "origin")?.clone()
    } else {
        current.clone()
    };
    if !there {
        save(
            c,
            t,
            fields([("moving", name.clone()), ("origin", origin.clone())]),
        )?;
        c.checkpoint()?;
        if let Err(e) = take(c, r, key, name, &go) {
            if py::is_error(&e) && NOT_MOVED.fullmatch(&e.code).is_some() {
                // So wherever it goes next, a person moved it.
                save(c, t, fields([("moving", Value::Null)]))?;
            }
            return Err(e);
        }
    }
    let from = if there && !again { Value::Null } else { origin };
    arrived(c, t, name, &from)?;
    Ok(true)
}

/// `_ways(c, r, key, name)`: where the ticket is, whether it is closed there, and how it gets to
/// the other status.
fn ways(c: &mut Store, r: &Value, key: &str, name: &Value) -> Result<(Value, bool, Go), Error> {
    if is(at(r, "provider")?, "linear") {
        let query = json!({
            "query": "query($id:String!){issue(id:$id){state{name type} team{states(first:100){nodes{id name}}}}}",
            "variables": {"id": key}});
        let answer = http(c, r, "/graphql", Some(&query), None)?;
        let found = at(at(&answer, "data")?, "issue")?;
        let wanted = folded(name)?;
        let mut target = Vec::new();
        for s in py::iterate(at(at(at(found, "team")?, "states")?, "nodes")?)? {
            if folded(at(&s, "name")?)? == wanted {
                target.push(at(&s, "id")?.clone());
            }
        }
        require(target.len() == 1, "unknown_status", &py::str(name))?;
        let state = at(found, "state")?;
        let kind = at(state, "type")?;
        let closed = one_of(kind, &["completed", "canceled", "duplicate"]);
        return Ok((
            at(state, "name")?.clone(),
            closed,
            Go::Linear(target.remove(0)),
        ));
    }
    let answer = http(
        c,
        r,
        &format!("/rest/api/3/issue/{key}?fields=status"),
        None,
        None,
    )?;
    let status = at(at(&answer, "fields")?, "status")?;
    let closed = is(at(at(status, "statusCategory")?, "key")?, "done");
    Ok((at(status, "name")?.clone(), closed, Go::Jira))
}

/// `go()` of `_ways`.
fn take(c: &mut Store, r: &Value, key: &str, name: &Value, go: &Go) -> Result<(), Error> {
    match go {
        Go::Linear(state) => {
            let query = json!({
                "query": "mutation($id:String!,$state:String!){issueUpdate(id:$id,input:{stateId:$state}){success}}",
                "variables": {"id": key, "state": state}});
            let done = http(c, r, "/graphql", Some(&query), None)?;
            let success = at(at(at(&done, "data")?, "issueUpdate")?, "success")?;
            require(success == &Value::Bool(true), "provider_error", "")
        }
        Go::Jira => {
            let path = format!("/rest/api/3/issue/{key}/transitions");
            let answer = http(c, r, &path, None, None)?;
            let wanted = folded(name)?;
            let mut target = None;
            for w in py::iterate(at(&answer, "transitions")?)? {
                if folded(at(at(&w, "to")?, "name")?)? == wanted && target.is_none() {
                    target = Some(at(&w, "id")?.clone());
                }
            }
            let Some(target) = target else {
                return Err(Error::new("unknown_status", py::str(name)));
            };
            http(
                c,
                r,
                &path,
                Some(&json!({"transition": {"id": target}})),
                None,
            )?;
            Ok(())
        }
    }
}

#[cfg(test)]
mod tests {
    //! Every call of `schedule` and `placed` that tests/test_ticket_voice.py makes, recorded in
    //! Python and made again here from the same home, clock, IDs and tracker answers: the result,
    //! each request and every record and event afterwards must be the same
    //! (engine-rs/shadow/record.py).
    use super::*;
    use crate::ops::twin::{Call, record, replay};
    use std::process::Command;

    #[test]
    fn the_voice_matches_python() {
        let cases = record(
            "test_ticket_voice",
            &[
                "--skip",
                "repos,source",
                "ticket_voice.schedule",
                "ticket_voice.placed",
            ],
        );
        let out = Command::new(std::env::current_exe().expect("test binary"))
            .args([
                "ops::ticket_voice::tests::replay_the_voice",
                "--exact",
                "--ignored",
                "--test-threads=1",
                "--nocapture",
            ])
            .env("MW_VOICE_CASES", &cases.0)
            .output()
            .expect("child test");
        assert!(
            out.status.success(),
            "{}{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        // The recording reaches each way a step can go.
        let text = std::fs::read_to_string(cases.0.join("cases.jsonl")).expect("cases");
        for needle in [
            "\"function\": \"ticket_voice.placed\"",
            "\"error\": \"http_502\"",
            "\"error\": \"http_429\"",
            "\"error\": \"unavailable\"",
            "question_not_on_ticket",
            "respondent_kind",
            "/transitions",
            "issueUpdate",
            "commentCreate",
            "/labels",
            "\"method\": \"DELETE\"",
            "\"leaving\"",
            "one decision is needed",
            "so it was not taken",
            "could not finish it",
            "needs a yes from the people",
            "do not go together",
            "title of this ticket looks",
            "could not work out what to change",
            "waits for a decision that the people",
            "comments, and replace that password",
        ] {
            assert!(text.contains(needle), "{needle} not reached");
        }
    }

    /// The Rust side of `the_voice_matches_python`, in a child process with the comparison clock.
    /// Without its cases it does nothing.
    #[test]
    #[ignore = "run by the_voice_matches_python"]
    fn replay_the_voice() {
        let Some(dir) = std::env::var_os("MW_VOICE_CASES").map(std::path::PathBuf::from) else {
            return;
        };
        let failed = replay(&dir, |c, (name, args): Call| match name {
            "ticket_voice.schedule" => schedule(c).map(|()| Value::Null),
            "ticket_voice.placed" => {
                let marks = args[2].as_array().cloned().unwrap_or_default();
                placed(c, &args[0], &args[1], &marks).map(Value::Bool)
            }
            other => panic!("{other} is not replayed here"),
        });
        assert!(
            failed.is_empty(),
            "{} cases differ:\n{}",
            failed.len(),
            failed
                .iter()
                .take(12)
                .cloned()
                .collect::<Vec<_>>()
                .join("\n")
        );
    }
}
