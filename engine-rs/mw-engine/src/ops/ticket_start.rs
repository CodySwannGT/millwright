//! Port of `engine/ticket_start.py`: one standing yes from the owner in place of one for each
//! ticket. Owns `start.show` and `start.set`; `work`, `signals`, `agents`, `worker_chunks` and
//! `readiness_operations` call the rest.
//!
//! Nothing here marks a ticket as approved. The answer is worked out at admission and again while
//! the work runs, so a change by the owner counts at once.

use super::{Owner, ticket_investigation, work};
use crate::py;
use crate::pylib::casefold::casefold;
use mw_core::digest;
use mw_store::{Error, Store, now, require};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;
use std::collections::HashMap;

pub const OWNER: Owner = Owner {
    module: "ticket_start",
    ops: &["start.show", "start.set"],
    // `ticket.revise` (from `fill`) is reached with `crate::call`, before any effect outside the
    // database.
    calls: &[],
    handle,
};

pub const KIND: &str = "ticket_start";
const DAY: i64 = 86400;
const MODES: &[&str] = &["ask", "chosen", "everything"];
const NAMES: [&str; 3] = ["ready", "hold", "authors"];
const FINISHED: &[&str] = &[
    "completed",
    "cancelled",
    "rejected",
    "integrated",
    "observing",
];
/// No status in the tracker keeps this back.
pub const LANDED: &[&str] = &[
    "completed",
    "cancelled",
    "rejected",
    "integrated",
    "observing",
    "sync_pending",
];
/// On a ticket's own `hold`: its status in the tracker says so, and not the owner.
pub const TRACKER: &str = "tracker";
/// These carry their own approval, or are not a change that somebody asked for.
pub const OWN_APPROVAL: &[&str] = &[
    "instrument",
    "experiment",
    "consultation",
    "monitor",
    "release_request",
    "review_target",
    "embedded_refresh",
    "lane_source",
    "lane_grant",
];
pub const FACTORY: &[&str] = &[
    "ticket.notice",
    "mission.scan",
    "guardrail.choose",
    "assurance",
    "product verification",
];
pub const NEXT: &[(&str, &str)] = &[
    (
        "authorization",
        "ticket.revise with authorized, or let tickets start within limits with start.set",
    ),
    ("start_unread", "the next complete read of the tracker"),
    (
        "start_waiting",
        "start.set with waiting include, for tickets that were there before",
    ),
    (
        "start_outside",
        "somebody on the team gives it the ready status, or start.set with this author",
    ),
    (
        "start_not_chosen",
        "the ready status, set after the last change of the text",
    ),
    (
        "start_ready_is_default",
        "start.set with a ready status that new tickets do not get by themselves",
    ),
    (
        "start_budget",
        "a smaller ticket budget, or an owner's approval for this ticket",
    ),
    ("start_risk", "an owner's approval for this ticket"),
    (
        "start_chain",
        "an owner's approval for this ticket: too many tickets came out of one another",
    ),
    (
        "start_day",
        "tomorrow's allowance, or a higher limit with start.set. Where a tool reports errors, a fifth of each day is kept for them",
    ),
    ("on_hold", "a different status in the tracker"),
    (
        "agent_limit",
        "nothing. The agent used up its limit. It is tried again by itself, at most an hour later",
    ),
    (
        "agent_stuck",
        "a look at the agent. It says for more than a week that its limit is used up. Sign it in again or change it with profile.put",
    ),
    (
        "no_agent",
        "an enrolled agent that may work on this project, with profile.put. A worker on another machine can take it as well",
    ),
];

/// `NEXT[reason]`, when there is one.
pub fn next(reason: &str) -> Option<&'static str> {
    NEXT.iter().find(|(k, _)| *k == reason).map(|(_, v)| *v)
}

fn meaning() -> Value {
    Value::Object(
        NEXT.iter()
            .map(|(k, v)| ((*k).to_string(), json!(v)))
            .collect(),
    )
}

fn limits_default() -> Value {
    json!({"ticket_seconds": 3600, "ticket_cash": 0, "day_tickets": 20, "day_seconds": 28800,
           "day_cash": 0, "chain": 3})
}

// ---- Python semantics ---------------------------------------------------------------------------

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(v, key)
}

fn get(v: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_opt(v, key)?.cloned().unwrap_or(Value::Null))
}

fn get_or(v: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_opt(v, key)?.cloned().unwrap_or(default))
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

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn record_or(c: &Store, kind: &str, id: &Value, default: Value) -> Result<Value, Error> {
    Ok(c.get_value(kind, id)?.unwrap_or(default))
}

fn gt(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(py::ordering(a, b)? == Ordering::Greater)
}

/// `max(a, b)`: the first on a tie.
fn max_of(a: &Value, b: &Value) -> Result<Value, Error> {
    Ok(if gt(b, a)? { b.clone() } else { a.clone() })
}

/// `type(v) in (int, float)`.
fn number(v: &Value) -> bool {
    matches!(v, Value::Number(_))
}

/// `type(v) is int`.
fn whole(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `set(a) & set(b)` is not empty, for lists of hashable values.
fn meets(a: &[Value], b: &Value) -> Result<bool, Error> {
    let b = py::iterate(b)?;
    for x in a {
        py::hashable(x)?;
        if b.iter().any(|y| eq(x, y)) {
            return Ok(true);
        }
    }
    Ok(false)
}

pub(crate) fn sort(values: &mut [Value]) -> Result<(), Error> {
    let mut failed = false;
    values.sort_by(|a, b| {
        py::cmp(a, b).unwrap_or_else(|| {
            failed = true;
            Ordering::Equal
        })
    });
    if failed {
        return Err(Error::raised("TypeError"));
    }
    Ok(())
}

// ---- The setting ---------------------------------------------------------------------------------

/// `active(c, project)`.
pub fn active(c: &Store, project: &Value) -> Result<Option<Value>, Error> {
    let rule = c.get_value(KIND, project)?;
    Ok(match rule {
        Some(rule) if truthy(&rule) && !is(at(&rule, "tickets")?, "ask") => Some(rule),
        _ => None,
    })
}

/// `watched(c, project)`: a status that holds tickets back does so also while the owner approves
/// each one.
pub fn watched(c: &Store, project: &Value) -> Result<Option<Value>, Error> {
    let rule = c.get_value(KIND, project)?;
    Ok(match rule {
        Some(rule)
            if truthy(&rule)
                && (!is(at(&rule, "tickets")?, "ask") || truthy(at(&rule, "hold")?)) =>
        {
            Some(rule)
        }
        _ => None,
    })
}

/// `names(rule)`: tells a reading of the tracker made for these names from one made for others.
fn names(rule: &Value) -> Result<String, Error> {
    let d = dig(&json!([at(rule, "ready")?, at(rule, "hold")?]))?;
    Ok(d[..16].to_string())
}

/// `terms(rule)`: who may start.
fn terms(rule: &Value) -> Result<Value, Error> {
    Ok(
        json!({"tickets": at(rule, "tickets")?, "ready": at(rule, "ready")?,
              "authors": at(rule, "authors")?}),
    )
}

/// `text(t)`: what the ticket says, as a digest.
pub fn text(t: &Value) -> Result<String, Error> {
    dig(&json!([at(t, "title")?, get(t, "tracker_body_hash")?]))
}

/// `ordinary(p, t)`.
pub fn ordinary(p: &Value, t: &Value) -> Result<bool, Error> {
    if truthy(&get(p, "delivery_lane")?)
        || truthy(&get(t, "own_approval")?)
        || !is(at(t, "role")?, "implementation")
    {
        return Ok(false);
    }
    for k in OWN_APPROVAL {
        if truthy(&get(t, k)?) {
            return Ok(false);
        }
    }
    Ok(true)
}

/// `crew(c, p, cash=0)`: enrolled agents that may change this project. One that costs money for
/// each run needs that much in the ticket's budget.
pub fn crew(c: &Store, p: &Value, cash: &Value) -> Result<Vec<Value>, Error> {
    let allowed = get(at(p, "policy")?, "profiles")?;
    let mut found = Vec::new();
    for x in c.all("profile")? {
        let ok = truthy(&get(&x, "enabled")?)
            && truthy(&get(&x, "authorized")?)
            && !is(at(&x, "provider")?, "offline")
            && gt(&get_or(&x, "expires", json!(0))?, &json!(now()))?
            && py::within(
                &get_or(&x, "roles", json!(["implementation"]))?,
                &json!("implementation"),
            )?
            && !truthy(&get(&x, "resume")?)
            && (!truthy(&get(&x, "projects")?) || py::within(at(&x, "projects")?, at(p, "id")?)?)
            && (!truthy(&allowed) || py::within(&allowed, at(&x, "id")?)?)
            && (!truthy(&get(&x, "metered")?) || py::le(at(&x, "enforced_cash")?, cash)?);
        if ok {
            found.push(at(&x, "id")?.clone());
        }
    }
    sort(&mut found)?;
    Ok(found)
}

/// `workers(c, p, t)`: who may work on a ticket that starts by itself and names nobody. `None`
/// when that is settled in another way.
pub fn workers(c: &Store, p: &Value, t: &Value) -> Result<Option<Vec<Value>>, Error> {
    if truthy(&get(t, "profiles")?)
        || !is(&get(t, "profile")?, "offline")
        || py::get_opt(t, "edits")?.is_some()
        || truthy(&get(t, "authorized")?)
        || active(c, at(p, "id")?)?.is_none()
        || !ordinary(p, t)?
    {
        return Ok(None);
    }
    let budget = get(t, "budget")?;
    let budget = if truthy(&budget) { budget } else { json!({}) };
    let cash = get_or(&budget, "cash", json!(0))?;
    let cash = if number(&cash) { cash } else { json!(0) };
    Ok(Some(crew(c, p, &cash)?))
}

/// `portable(c, p, t)`: a worker on another machine gets no ticket that names an agent or that one
/// here can do.
pub fn portable(c: &Store, p: &Value, t: &Value) -> Result<bool, Error> {
    let profiles = get(t, "profiles")?;
    let options = if truthy(&profiles) {
        profiles
    } else {
        let profile = get(t, "profile")?;
        json!([if truthy(&profile) {
            profile
        } else {
            json!("offline")
        }])
    };
    if !eq(&options, &json!(["offline"])) {
        return Ok(false);
    }
    Ok(workers(c, p, t)?.is_none_or(|w| w.is_empty()))
}

/// `staffed(c, t)`: the ticket as it goes to the router on this machine.
pub fn staffed(c: &Store, t: &Value) -> Result<Value, Error> {
    let p = c.need_value("project", at(t, "project")?)?;
    let found = workers(c, &p, t)?;
    require(!matches!(&found, Some(w) if w.is_empty()), "no_agent", "")?;
    Ok(match found {
        Some(w) => py::merge(t, json!({"profiles": w})),
        None => t.clone(),
    })
}

pub fn link(c: &Store, t: &Value) -> Result<Value, Error> {
    if truthy(&get(t, "external")?) {
        let key = dig(&json!([at(t, "project")?, at(t, "external")?]))?;
        record_or(c, "source", &json!(key), json!({}))
    } else {
        Ok(json!({}))
    }
}

pub fn origin(c: &Store, t: &Value) -> Result<&'static str, Error> {
    if truthy(&get(t, "external")?) && !truthy(&get(t, "own_issue")?) {
        let seen = get_or(&link(c, t)?, "seen", json!({}))?;
        return Ok(if truthy(&get(&seen, "outside")?) {
            "outside"
        } else {
            "team"
        });
    }
    if truthy(&get(t, "episode")?) {
        return Ok("alert");
    }
    let source = get(t, "source")?;
    Ok(
        if truthy(&get(t, "parent")?) || FACTORY.iter().any(|f| is(&source, f)) {
            "agent"
        } else {
            "team"
        },
    )
}

/// `own(c, p, t)`: the factory's own tickets have no issue in the tracker.
pub fn own(c: &Store, p: &Value, t: &Value) -> Result<bool, Error> {
    Ok(!truthy(&get(t, "external")?) && steady(c, p, t)?)
}

/// `steady(c, p, t)`: whether the standing yes holds for an alert that stops or returns. Its
/// cause is usually still there.
pub fn steady(c: &Store, p: &Value, t: &Value) -> Result<bool, Error> {
    if !ordinary(p, t)? {
        return Ok(false);
    }
    Ok(match active(c, at(p, "id")?)? {
        Some(rule) => is(at(&rule, "tickets")?, "everything"),
        None => false,
    })
}

/// `observe(rule, old, title, body_hash, fact, closed, again, ours)`: what the tracker says about
/// one ticket. `ours` is Python's `ours` callback (`ticket_voice.placed`).
#[allow(clippy::too_many_arguments)]
pub fn observe(
    rule: &Value,
    old: &Value,
    title: &Value,
    body_hash: &Value,
    fact: &Value,
    ours: &mut dyn FnMut(&[Value]) -> Result<bool, Error>,
    closed: bool,
    again: bool,
) -> Result<Value, Error> {
    let mut marks: Vec<Value> = Vec::new();
    for m in py::iterate(at(fact, "marks")?)? {
        let Value::String(m) = m else {
            return Err(Error::raised("AttributeError"));
        };
        let m = json!(casefold(py::strip(&m)));
        if !marks.iter().any(|x| eq(x, &m)) {
            marks.push(m);
        }
    }
    let before = get_or(old, "seen", json!({}))?;
    let mut given = at(fact, "default")?.clone();
    if given.is_null() {
        // Jira does not say which status new tickets get. A stranger's ticket that never was in
        // another one got it by itself.
        let seen_so = eq(&get(&before, "names")?, &json!(names(rule)?));
        given = json!(
            truthy(at(fact, "outside")?)
                && !truthy(&get(&before, "chosen")?)
                && (!seen_so || truthy(at(&before, "default")?))
        );
    }
    let ready = meets(&marks, at(rule, "ready")?)?;
    let default = truthy(&given) && ready;
    let mut chosen = Value::Null;
    // Where the factory itself put the ticket says nothing new about that, neither yes nor no.
    let placed = ours(&marks)?;
    // A new issue begins somewhere. Where the factory's own one began, nobody has said "not now"
    // by that.
    let hold = py::iterate(at(rule, "hold")?)?;
    for x in &hold {
        py::hashable(x)?;
    }
    let mut held: Vec<String> = marks
        .iter()
        .filter(|m| hold.iter().any(|h| eq(m, h)))
        .filter_map(|m| m.as_str().map(str::to_string))
        .collect();
    held.sort();
    let held = json!(held);
    let free = py::truthy(&held)
        && truthy(&get(fact, "own")?)
        && (placed
            || truthy(at(fact, "unmoved")?)
                && if truthy(old) {
                    eq(&get(&before, "free")?, &held)
                } else {
                    truthy(&get(fact, "triage")?) || at(fact, "default")? != &Value::Bool(false)
                });
    if placed {
        chosen = get(&before, "chosen")?;
    } else if ready && !default {
        chosen = if truthy(&get(&before, "placed")?) {
            Value::Null
        } else {
            get(&before, "chosen")?
        };
        if !truthy(&chosen) {
            chosen = json!(dig(&json!([title, body_hash]))?);
        }
    }
    let mut shut = get_or(&before, "closed", json!(0))?;
    let mut opened = get(&before, "opened")?;
    let route = get(old, "route")?;
    if py::within(at(rule, "routes")?, &route)? {
        // It is listed once its first complete read is over.
        let edge = max_of(
            at(rule, "since")?,
            &get_or(rule, "everything_since", json!(0))?,
        )?;
        if closed && py::le(&shut, &edge)? {
            shut = json!(now());
        }
        if again && !placed && gt(&shut, &edge)? {
            opened = json!(now());
        }
    }
    let mut out = Map::new();
    if placed {
        out.insert("placed".into(), json!(true));
    }
    if truthy(&shut) {
        out.insert("closed".into(), shut);
    }
    if truthy(&opened) {
        out.insert("opened".into(), opened);
    }
    if truthy(
        &py::get_opt(fact, "finished")?
            .cloned()
            .unwrap_or(Value::Null),
    ) {
        out.insert("finished".into(), json!(true));
    }
    let outside = at(fact, "outside")?.clone();
    let author = if truthy(&outside) {
        at(fact, "author")?.clone()
    } else {
        Value::Null
    };
    out.insert("names".into(), json!(names(rule)?));
    out.insert("outside".into(), outside);
    out.insert("author".into(), author);
    out.insert("hold".into(), json!(py::truthy(&held) && !free));
    out.insert("chosen".into(), chosen);
    out.insert("default".into(), json!(default));
    if free {
        out.insert("free".into(), held);
    }
    Ok(Value::Object(out))
}

/// `first_read(c, rule, route)`: tickets that were there when a tracker was first read do not
/// start by surprise.
pub fn first_read(c: &Store, rule: &Value, route: &Value) -> Result<(), Error> {
    if !py::within(at(rule, "routes")?, route)? {
        let Value::String(route) = route else {
            return Err(Error::raised("TypeError"));
        };
        let mut routes = at(rule, "routes")?.as_object().cloned().unwrap_or_default();
        routes.insert(route.clone(), json!(now()));
        let data = py::merge(rule, json!({"routes": routes}));
        work::put(c, KIND, at(rule, "project")?, &data, Some(at(rule, "rev")?))?;
    }
    Ok(())
}

/// `start_anew(c, project, routes)`: the next complete read of these lists counts as their first
/// one.
pub fn start_anew(c: &Store, project: &Value, routes: &[String]) -> Result<(), Error> {
    let rule = record_or(c, KIND, project, json!({}))?;
    let empty = json!({});
    let before = py::get_opt(&rule, "routes")?.unwrap_or(&empty);
    let Value::Object(listed) = before else {
        return Err(Error::raised("AttributeError"));
    };
    let left: Map<String, Value> = listed
        .iter()
        .filter(|(ident, _)| !routes.contains(ident))
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    if left.len() != listed.len() {
        let data = py::merge(&rule, json!({"routes": left}));
        work::put(c, KIND, project, &data, Some(at(&rule, "rev")?))?;
    }
    Ok(())
}

/// One project's use in the last 24 hours.
#[derive(Debug, Clone)]
pub struct Used {
    tickets: Vec<Value>,
    pub seconds: Value,
    cash: Value,
}

impl Default for Used {
    fn default() -> Self {
        Used {
            tickets: Vec::new(),
            seconds: json!(0),
            cash: json!(0),
        }
    }
}

/// `Usage`: what started without a person in the last 24 hours. Read once for each scan of the
/// queue.
#[derive(Debug, Default)]
pub struct Usage {
    projects: Option<HashMap<String, Used>>,
    /// The part of it that went to reported errors.
    errors: HashMap<String, Used>,
    reported: Option<Vec<Value>>,
}

/// `USUAL`: the seconds a ticket asks for when nobody said otherwise.
pub const USUAL: i64 = 900;
/// `KEPT`: one part in five of each day stays free for errors that a tool reports, and at least
/// enough for one of them.
const KEPT: i64 = 5;

impl Usage {
    pub fn new() -> Self {
        Self::default()
    }

    fn projects(&mut self, c: &Store) -> Result<&HashMap<String, Used>, Error> {
        if self.projects.is_none() {
            let mut found: HashMap<String, Used> = HashMap::new();
            let when = json!(now());
            let since = py::sub(&when, &json!(DAY))?;
            for a in c.all("attempt")? {
                let start = get(&a, "start")?;
                if !truthy(&start) {
                    continue;
                }
                let key = py::hashable(at(&start, "project")?)
                    .map(|_| py::str(at(&start, "project").unwrap_or(&Value::Null)))?;
                let alert = is(&get(&start, "origin")?, "alert");
                found.entry(key.clone()).or_default();
                if alert {
                    self.errors.entry(key.clone()).or_default();
                }
                let errors = &mut self.errors;
                let mut rows = |f: &mut dyn FnMut(&mut Used) -> Result<(), Error>| {
                    f(found.get_mut(&key).expect("made above"))?;
                    if alert {
                        f(errors.get_mut(&key).expect("made above"))?;
                    }
                    Ok::<(), Error>(())
                };
                // Reading a ticket takes time from the day, and is not another ticket.
                if gt(at(&a, "started")?, &since)? && !py::within(&start, &json!("prepares"))? {
                    let ticket = at(&a, "ticket")?.clone();
                    rows(&mut |row| {
                        if !row.tickets.iter().any(|x| eq(x, &ticket)) {
                            row.tickets.push(ticket.clone());
                        }
                        Ok(())
                    })?;
                }
                let end = if is(at(&a, "state")?, "active") {
                    work::ends(&a, &when)?
                } else {
                    get_or(&a, "ended", at(&a, "expires")?.clone())?
                };
                if gt(&end, &since)? {
                    // Of work that began earlier, only the part within these 24 hours counts.
                    // Waiting for others is no work.
                    let part = if is(at(&a, "state")?, "active") {
                        work::worked(&a, &since)?
                    } else {
                        work::worked(&py::merge(&a, json!({"ended": end})), &since)?
                    };
                    rows(&mut |row| {
                        row.seconds = py::add(&row.seconds, &part)?;
                        let reservation = record_or(c, "reservation", at(&a, "id")?, json!({}))?;
                        let debit = get_or(&reservation, "debit", json!({}))?;
                        row.cash = py::add(&row.cash, &get_or(&debit, "cash", json!(0))?)?;
                        Ok(())
                    })?;
                }
            }
            self.projects = Some(found);
        }
        Ok(self.projects.as_ref().expect("filled above"))
    }

    pub fn of(&mut self, c: &Store, project: &Value) -> Result<Used, Error> {
        let key = py::str(project);
        Ok(self.projects(c)?.get(&key).cloned().unwrap_or_default())
    }

    /// `reported`: the projects for which a tool can report errors.
    pub fn reported(&mut self, c: &Store) -> Result<&[Value], Error> {
        if self.reported.is_none() {
            let mut found = Vec::new();
            for r in c.all("route")? {
                if truthy(&get(&r, "enabled")?) && py::within(at(&r, "actions")?, &json!("intake"))?
                {
                    let project = at(&r, "project")?.clone();
                    py::hashable(&project)?;
                    if !found.iter().any(|x| eq(x, &project)) {
                        found.push(project);
                    }
                }
            }
            self.reported = Some(found);
        }
        Ok(self.reported.as_deref().expect("filled above"))
    }

    /// `full(t, limits, seconds, cash, starts=True)`: whether the day has no room for this
    /// ticket. Some of it is kept for reported errors, which cannot wait until tomorrow. The first
    /// other ticket of a day always finds room, however small the limits are. What is done for a
    /// ticket that runs already is no other ticket.
    pub fn full(
        &mut self,
        c: &Store,
        t: &Value,
        limits: &Value,
        seconds: &Value,
        cash: &Value,
        starts: bool,
    ) -> Result<bool, Error> {
        let project = at(t, "project")?;
        let used = self.of(c, project)?;
        let errors = self
            .errors
            .get(&py::str(project))
            .cloned()
            .unwrap_or_default();
        let id = at(t, "id")?;
        let others = used
            .tickets
            .iter()
            .any(|x| !errors.tickets.iter().any(|e| eq(e, x)) && !eq(x, id));
        let keeps = !truthy(&get(t, "episode")?) && others && {
            let project = project.clone();
            self.reported(c)?.iter().any(|x| eq(x, &project))
        };
        let mine = used.tickets.iter().any(|x| eq(x, id));
        let rows = [
            (
                at(limits, "day_tickets")?,
                json!(used.tickets.len()),
                json!(i64::from(starts && !mine)),
                json!(errors.tickets.len()),
                json!(0),
            ),
            (
                at(limits, "day_seconds")?,
                used.seconds.clone(),
                seconds.clone(),
                errors.seconds.clone(),
                json!(USUAL),
            ),
            (
                at(limits, "day_cash")?,
                used.cash.clone(),
                cash.clone(),
                errors.cash.clone(),
                json!(0),
            ),
        ];
        for (limit, spent, more, gone, least) in rows {
            let kept = if keeps && truthy(&more) {
                let part = py::truediv(limit, &json!(KEPT))?;
                max_of(&json!(0), &py::sub(&max_of(&least, &part)?, &gone)?)?
            } else {
                json!(0)
            };
            if gt(&py::add(&spent, &more)?, &py::sub(limit, &kept)?)? {
                return Ok(true);
            }
        }
        Ok(false)
    }
}

/// `held(c, t)`.
pub fn held(c: &Store, t: &Value) -> Result<bool, Error> {
    if !truthy(&get(t, "external")?) || watched(c, at(t, "project")?)?.is_none() {
        return Ok(false);
    }
    let seen = get(&link(c, t)?, "seen")?;
    // An older version drops what was seen when it reads a changed ticket. The next complete read
    // says it again.
    Ok(if truthy(&seen) {
        truthy(at(&seen, "hold")?)
    } else {
        is(&get(t, "hold")?, TRACKER)
    })
}

/// `unread(c, t)`: whether its status may hold this ticket back is not known.
pub fn unread(c: &Store, t: &Value) -> Result<bool, Error> {
    let rule = if truthy(&get(t, "external")?) {
        watched(c, at(t, "project")?)?
    } else {
        None
    };
    let row = match &rule {
        Some(rule) if truthy(at(rule, "hold")?) => link(c, t)?,
        _ => json!({}),
    };
    let id = get(&row, "route")?;
    let id = if truthy(&id) { id } else { json!("") };
    let route = record_or(c, "route", &id, json!({}))?;
    if !truthy(&get(&route, "enabled")?) || !py::within(at(&route, "actions")?, &json!("sync"))? {
        return Ok(false);
    }
    let seen = get_or(&row, "seen", json!({}))?;
    let Some(rule) = rule else {
        return Err(Error::raised("TypeError"));
    };
    Ok(!eq(&get(&seen, "names")?, &json!(names(&rule)?)))
}

/// `own_hold(c, t, wanted)`: what the owner's word on a hold leaves on the ticket.
pub fn own_hold(c: &Store, t: &Value, wanted: &Value) -> Result<Value, Error> {
    if truthy(wanted) {
        return Ok(json!(true));
    }
    let state = at(t, "state")?;
    Ok(
        if !LANDED.iter().any(|x| is(state, x)) && (held(c, t)? || unread(c, t)?) {
            json!(TRACKER)
        } else {
            json!(false)
        },
    )
}

/// `mirror(c, t, hold)`: a version without this setting knows only a ticket's own hold.
pub fn mirror(c: &Store, t: &Value, hold: bool) -> Result<(), Error> {
    let state = at(t, "state")?;
    if hold && !truthy(&get(t, "hold")?) && !LANDED.iter().any(|x| is(state, x)) {
        work::put(
            c,
            "ticket",
            at(t, "id")?,
            &py::merge(t, json!({"hold": TRACKER})),
            None,
        )?;
    } else if !hold && is(&get(t, "hold")?, TRACKER) {
        work::put(
            c,
            "ticket",
            at(t, "id")?,
            &py::merge(t, json!({"hold": false})),
            None,
        )?;
    }
    Ok(())
}

/// `_read_lately(c, route)`.
fn read_lately(c: &Store, route: &Value) -> Result<bool, Error> {
    let row = record_or(c, "sync", route, json!({}))?;
    let r = record_or(c, "route", route, json!({}))?;
    if !truthy(&get(&r, "enabled")?) || !truthy(&get(&row, "complete")?) {
        return Ok(false);
    }
    let age = py::sub(&json!(now()), &get_or(&row, "updated", json!(0))?)?;
    Ok(py::le(&json!(0), &age)? && py::le(&age, &json!(300))?)
}

/// `reasons(c, p, t, admit=True, usage=None, rule=None)`: empty when the owner's standing yes
/// covers this ticket.
pub fn reasons(
    c: &Store,
    p: &Value,
    t: &Value,
    admit: bool,
    usage: Option<&mut Usage>,
    rule: Option<&Value>,
) -> Result<Vec<String>, Error> {
    let rule = match rule.filter(|r| truthy(r)) {
        Some(r) => Some(r.clone()),
        None => active(c, at(p, "id")?)?,
    };
    let Some(rule) = rule else {
        return Ok(vec!["authorization".into()]);
    };
    if !ordinary(p, t)? {
        return Ok(vec!["authorization".into()]);
    }
    let mut why: Vec<String> = Vec::new();
    let start = get_or(t, "start", json!({}))?;
    let begun = eq(&get(&start, "text")?, &json!(text(t)?));
    let mut chosen = begun && eq(&get(&start, "terms")?, &terms(&rule)?);
    let mut came = at(t, "created")?.clone();
    let chosen_mode = is(at(&rule, "tickets")?, "chosen");
    let since;
    if truthy(&get(t, "external")?) {
        let row = link(c, t)?;
        let seen = get_or(&row, "seen", json!({}))?;
        if !eq(&get(&seen, "names")?, &json!(names(&rule)?))
            || !py::within(at(&rule, "routes")?, &get(&row, "route")?)?
            || !read_lately(c, at(&row, "route")?)?
        {
            return Ok(vec!["authorization".into(), "start_unread".into()]);
        }
        chosen = chosen || eq(at(&seen, "chosen")?, &json!(text(t)?));
        let author = at(&seen, "author")?;
        let author = match author {
            Value::String(a) if !a.is_empty() => casefold(a),
            a if !truthy(a) => String::new(),
            _ => return Err(Error::raised("AttributeError")),
        };
        if truthy(at(&seen, "outside")?)
            && !chosen
            && !py::within(at(&rule, "authors")?, &json!(author))?
        {
            why.push("start_outside".into());
        } else if truthy(at(&seen, "default")?) && chosen_mode {
            why.push("start_ready_is_default".into());
        } else if chosen_mode && !chosen {
            why.push("start_not_chosen".into());
        }
        let route = py::value::getitem_value(at(&rule, "routes")?, at(&row, "route")?)?.clone();
        since = max_of(at(&rule, "since")?, &route)?;
        came = max_of(&came, &get_or(&seen, "opened", json!(0))?)?;
    } else {
        if chosen_mode && !chosen {
            why.push("start_not_chosen".into());
        }
        since = at(&rule, "since")?.clone();
    }
    if !begun {
        let included = get_or(&rule, "included", json!([]))?;
        let waiting = (py::le(&came, &since)? && !py::within(&included, at(t, "id")?)?)
            || (!chosen && py::le(&came, &get_or(&rule, "everything_since", json!(0))?)?);
        if waiting {
            why.push("start_waiting".into());
        }
    }
    let limits = at(&rule, "limits")?.clone();
    let budget = get(t, "budget")?;
    let budget = if truthy(&budget) { budget } else { json!({}) };
    let seconds = get_or(&budget, "seconds", json!(USUAL))?;
    let cash = get_or(&budget, "cash", json!(0))?;
    if !(number(&seconds) && number(&cash)) {
        let mut out = vec!["authorization".to_string()];
        out.extend(why);
        out.push("start_budget".into());
        return Ok(out);
    }
    if gt(&seconds, at(&limits, "ticket_seconds")?)? || gt(&cash, at(&limits, "ticket_cash")?)? {
        why.push("start_budget".into());
    }
    if !is(&get(t, "risk")?, "routine") {
        why.push("start_risk".into());
    }
    if gt(&get_or(t, "depth", json!(0))?, at(&limits, "chain")?)? {
        why.push("start_chain".into());
    }
    if admit && why.is_empty() {
        let mut own = Usage::new();
        let usage = match usage {
            Some(u) => u,
            None => &mut own,
        };
        if usage.full(c, t, &limits, &seconds, &cash, true)? {
            why.push("start_day".into());
        }
    }
    if why.is_empty() {
        return Ok(why);
    }
    let mut out = vec!["authorization".to_string()];
    out.extend(why);
    Ok(out)
}

/// `evidence(c, t)`: kept with the attempt, whose yes this work relied on.
pub fn evidence(c: &Store, t: &Value) -> Result<Value, Error> {
    if let Some(Value::Object(given)) = t.get("consultation")
        && given.contains_key("prepares")
    {
        let mut start = Map::new();
        start.insert("project".into(), at(t, "project")?.clone());
        for k in ["prepares", "judges"] {
            if let Some(v) = given.get(k) {
                start.insert(k.into(), v.clone());
            }
        }
        return Ok(json!({"start": start}));
    }
    if truthy(&get(t, "authorized")?) {
        return Ok(json!({}));
    }
    let Some(rule) = active(c, at(t, "project")?)? else {
        return Ok(json!({}));
    };
    if !ordinary(&c.need_value("project", at(t, "project")?)?, t)? {
        return Ok(json!({}));
    }
    Ok(
        json!({"start": {"project": at(t, "project")?, "rule": at(&rule, "rev")?,
                        "terms": terms(&rule)?, "text": text(t)?, "origin": origin(c, t)?}}),
    )
}

/// `fill(c)`: an alert that the project already maps to one outcome needs nobody to repeat it.
pub fn fill(c: &mut Store) -> Result<(), Error> {
    for t in c.all("ticket")? {
        if !is(at(&t, "state")?, "submitted") && !truthy(&get(&t, "source_changed")?) {
            continue;
        }
        let key = py::str(at(&t, "id")?);
        super::faults::aside(c, "ticket", &key, |c| fill_one(c, t))?;
    }
    Ok(())
}

fn fill_one(c: &mut Store, mut t: Value) -> Result<(), Error> {
    if truthy(&get(&t, "source_changed")?)
        && truthy(&get(&t, "episode")?)
        && !truthy(&get(&t, "external")?)
        && !truthy(&get(&t, "attempt")?)
        && !FINISHED.iter().any(|s| is(&t["state"], s))
        && steady(c, &c.need_value("project", at(&t, "project")?)?, &t)?
    {
        // Its alert stopped before the standing yes, or under a version that made that a reason to
        // wait.
        let mut row = t.as_object().cloned().unwrap_or_default();
        row.shift_remove("source_changed");
        let id = at(&t, "id")?.clone();
        t = work::put(c, "ticket", &id, &Value::Object(row), None)?;
    }
    if !is(at(&t, "state")?, "submitted")
        || truthy(&get(&t, "attempt")?)
        || truthy(&get(&t, "authorized")?)
        || truthy(&get(&t, "hold")?)
        || (truthy(at(&t, "scope")?) && truthy(at(&t, "acceptance")?))
    {
        return Ok(());
    }
    let p = c.need_value("project", at(&t, "project")?)?;
    let review = get_or(at(&p, "policy")?, "review", json!({}))?;
    if !truthy(&get(&review, "bindings")?)
        || active(c, at(&p, "id")?)?.is_none()
        || !reasons(c, &p, &t, false, None, None)?.is_empty()
        || held(c, &t)?
    {
        return Ok(());
    }
    let found = ticket_investigation::current(c, &p, &t)?;
    if truthy(at(&found, "ready")?) && truthy(at(&found, "gaps")?) {
        let proposal = at(&found, "proposal")?.clone();
        let mut inside = true;
        for gap in py::iterate(at(&found, "gaps")?)? {
            py::hashable(&gap)?;
            if !py::iterate(&proposal)?.iter().any(|k| eq(k, &gap)) {
                inside = false;
                break;
            }
        }
        if inside {
            crate::call(
                c,
                "ticket.revise",
                &json!({"ticket": at(&t, "id")?, "expected": at(&t, "rev")?,
                        "changes": proposal}),
            )?;
        }
    }
    Ok(())
}

/// `resume(c)`: a version without this setting suspends work that relied on it. Go on once nothing
/// else is in the way.
pub fn resume(c: &mut Store) -> Result<(), Error> {
    for t in c.all("ticket")? {
        if !is(at(&t, "state")?, "suspended") {
            continue;
        }
        let key = py::str(at(&t, "id")?);
        super::faults::aside(c, "ticket", &key, |c| resume_one(c, &t))?;
    }
    Ok(())
}

fn resume_one(c: &mut Store, t: &Value) -> Result<(), Error> {
    let start = get_or(t, "start", json!({}))?;
    let candidate = get(t, "candidate")?;
    let candidate = if truthy(&candidate) {
        candidate
    } else {
        json!("")
    };
    if !is(at(t, "cause")?, "ineligible")
        || truthy(&get(t, "authorized")?)
        || truthy(&get(t, "attempt")?)
        || !eq(&get(&start, "text")?, &json!(text(t)?))
        || truthy(&get(t, "review_target")?)
        || truthy(&get(t, "review_submission")?)
        // From there on, something may have landed.
        || c.get_value("pr", &candidate)?.is_some_and(|x| truthy(&x))
    {
        return Ok(());
    }
    let last = get(t, "last_attempt")?;
    let last = if truthy(&last) { last } else { json!("") };
    let last = record_or(c, "attempt", &last, json!({}))?;
    if truthy(&get(&last, "start")?)
        && is(&get(&last, "reason")?, "ineligible")
        && !truthy(&get(&last, "launching")?)
        && work::blockers(c, t, false, &json!("local"), false, None)?.is_empty()
    {
        work::transition(
            c,
            t,
            "ready",
            &json!("the owner's setting counts again"),
            json!({}),
        )?;
    }
    Ok(())
}

/// `stopped(c, rule)`: work that had begun and no longer fits, because the owner changed who may
/// start.
fn stopped(c: &Store, rule: &Value) -> Result<Vec<Value>, Error> {
    let p = c.need_value("project", at(rule, "project")?)?;
    let new = terms(rule)?;
    let mut found = Vec::new();
    for t in c.all("ticket")? {
        let old = get(&get_or(&t, "start", json!({}))?, "terms")?;
        if !eq(at(&t, "project")?, at(&p, "id")?)
            || !truthy(&old)
            || eq(&old, &new)
            || truthy(&get(&t, "authorized")?)
            || !eq(at(at(&t, "start")?, "text")?, &json!(text(&t)?))
            || FINISHED
                .iter()
                .any(|x| is(at(&t, "state").unwrap_or(&Value::Null), x))
        {
            continue;
        }
        let why = reasons(c, &p, &t, false, None, None)?;
        if why.is_empty() {
            continue;
        }
        let mut changed = Map::new();
        if let Value::Object(n) = &new {
            for (k, now_value) in n {
                let before = py::value::getitem(&old, k)?.clone();
                if !eq(&before, now_value) {
                    changed.insert(k.clone(), json!({"before": before, "now": now_value}));
                }
            }
        }
        found.push(json!({"ticket": at(&t, "id")?, "state": at(&t, "state")?,
                          "stopped": "terms changed", "reasons": why, "changed": changed}));
    }
    Ok(found)
}

/// `_names(value)`.
fn names_of(value: &Value) -> Result<Value, Error> {
    let ok = match value {
        Value::Array(a) => {
            a.len() <= 50
                && a.iter().all(|v| {
                    v.as_str()
                        .is_some_and(|v| !py::strip(v).is_empty() && py::len(v) <= 100)
                })
        }
        _ => false,
    };
    require(ok, "invalid_names", "")?;
    let mut out: Vec<String> = Vec::new();
    for v in value.as_array().into_iter().flatten() {
        let v = casefold(py::strip(v.as_str().unwrap_or_default()));
        if !out.contains(&v) {
            out.push(v);
        }
    }
    out.sort();
    Ok(json!(out))
}

/// `_limits(value, before)`.
fn limits_of(value: &Value, before: &Value) -> Result<Value, Error> {
    let defaults = limits_default();
    let ok = match value {
        Value::Object(m) => m.keys().all(|k| defaults.get(k).is_some()),
        _ => false,
    };
    require(ok, "invalid_limits", "")?;
    let mut merged = before.as_object().cloned().unwrap_or_default();
    for (k, v) in value.as_object().into_iter().flatten() {
        merged.insert(k.clone(), v.clone());
    }
    for (key, amount) in &merged {
        let typed = whole(amount) || (key.contains("cash") && amount.is_f64());
        let ok = typed && py::le(&json!(0), amount)? && py::lt(amount, &json!(1_000_000_000))?;
        require(ok, "invalid_limits", key)?;
    }
    let m = Value::Object(merged.clone());
    let n = |k: &str| at(&m, k).cloned();
    let ok = gt(&n("ticket_seconds")?, &json!(0))?
        && py::le(&n("ticket_seconds")?, &n("day_seconds")?)?
        && gt(&n("day_tickets")?, &json!(0))?
        && py::le(&n("ticket_cash")?, &n("day_cash")?)?
        && py::le(&n("chain")?, &json!(6))?;
    require(ok, "invalid_limits", "")?;
    Ok(m)
}

/// `outlook(c, p, rule)`: where every open ticket would stand under this setting.
fn outlook(c: &mut Store, p: &Value, rule: Option<&Value>) -> Result<Value, Error> {
    let mut why: Vec<(String, i64)> = Vec::new();
    let mut outside: Vec<(String, i64)> = Vec::new();
    let mut starts: Vec<Value> = Vec::new();
    let (mut incomplete, mut total) = (0i64, 0i64);
    let mut reads = work::QueueReads::new();
    fn count(list: &mut Vec<(String, i64)>, key: String) {
        match list.iter_mut().find(|(k, _)| *k == key) {
            Some((_, n)) => *n += 1,
            None => list.push((key, 1)),
        }
    }
    for t in c.all("ticket")? {
        if !eq(at(&t, "project")?, at(p, "id")?)
            || !work::CLAIMABLE
                .iter()
                .any(|x| is(at(&t, "state").unwrap_or(&Value::Null), x))
            || truthy(&get(&t, "external_closed")?)
        {
            continue;
        }
        total += 1;
        let found = if truthy(&get(&t, "authorized")?) {
            Vec::new()
        } else {
            reasons(c, p, &t, false, None, rule)?
        };
        for r in &found {
            if r != "authorization" || found.len() == 1 {
                count(&mut why, r.clone());
            }
        }
        if found.iter().any(|r| r == "start_outside") {
            let author = at(at(&link(c, &t)?, "seen")?, "author")?.clone();
            let author = if truthy(&author) {
                py::str(&author)
            } else {
                "unknown".to_string()
            };
            count(&mut outside, author);
        }
        if found.is_empty() {
            let gaps = work::blockers(c, &t, false, &json!("local"), false, Some(&mut reads))?
                .into_iter()
                .any(|r| {
                    r.starts_with("missing_")
                        || r == "unverified_acceptance"
                        || r == "source_changed"
                });
            if gaps {
                incomplete += 1;
            } else {
                starts.push(at(&t, "id")?.clone());
            }
        }
    }
    why.sort_by(|a, b| a.0.cmp(&b.0));
    // `Counter.most_common`: by count, then first seen.
    outside.sort_by_key(|x| std::cmp::Reverse(x.1));
    outside.truncate(10);
    let complete = starts.len();
    sort(&mut starts)?;
    starts.truncate(20);
    Ok(json!({
        "open": total, "complete": complete, "tickets": starts, "need_details": incomplete,
        "wait_for": why.into_iter().map(|(k, n)| (k, json!(n))).collect::<Map<String, Value>>(),
        "outside_authors": outside.into_iter().map(|(k, n)| (k, json!(n))).collect::<Map<String, Value>>(),
    }))
}

fn show(c: &mut Store, a: &Value) -> Result<Value, Error> {
    require(
        a.as_object()
            .is_some_and(|m| m.keys().all(|k| k == "project")),
        "invalid_start",
        "",
    )?;
    let p = c.need_value("project", at(a, "project")?)?;
    let Some(rule) = c.get_value(KIND, at(&p, "id")?)?.filter(truthy) else {
        return Ok(
            json!({"project": at(&p, "id")?, "revision": 0, "tickets": "ask",
                         "limits": limits_default(), "people": super::ticket_people::count(c, at(&p, "id")?)?,
                         "next": "Every ticket waits for ticket.revise with authorized. Preview start.set to change that."}),
        );
    };
    let used = Usage::new().of(c, at(&p, "id")?)?;
    let seconds = match &used.seconds {
        Value::Number(n) if n.is_f64() => json!(py::round_int(n.as_f64().unwrap_or(0.0))),
        v => v.clone(),
    };
    let mut out = Map::new();
    out.insert("project".into(), at(&p, "id")?.clone());
    out.insert("revision".into(), at(&rule, "rev")?.clone());
    out.insert("tickets".into(), at(&rule, "tickets")?.clone());
    out.insert("limits".into(), at(&rule, "limits")?.clone());
    for k in NAMES {
        out.insert(k.into(), at(&rule, k)?.clone());
    }
    out.insert("agents".into(), json!(crew(c, &p, &json!(0))?));
    out.insert(
        "last_day".into(),
        json!({"tickets": used.tickets.len(), "seconds": seconds, "cash": used.cash}),
    );
    let now_open = if !is(at(&rule, "tickets")?, "ask") {
        let current = active(c, at(&p, "id")?)?;
        outlook(c, &p, current.as_ref())?
    } else {
        Value::Null
    };
    out.insert("now".into(), now_open);
    out.insert("stopped".into(), json!(stopped(c, &rule)?));
    out.insert("agent".into(), get(&rule, "agent")?);
    let pid = at(&p, "id")?.clone();
    out.insert("filling".into(), super::ticket_prepare::summary(c, &pid)?);
    out.insert("look".into(), super::second_look::summary(c, &pid)?);
    out.insert(
        "faster_checks".into(),
        super::faster_checks::summary(c, &pid)?,
    );
    out.insert("tell".into(), get(&rule, "tell")?);
    out.insert(
        "on_the_tickets".into(),
        super::ticket_voice::summary(c, &pid)?,
    );
    out.insert("people".into(), super::ticket_people::count(c, &pid)?);
    let tell = get(&rule, "tell")?;
    out.insert(
        "warnings".into(),
        super::ticket_voice::warnings(c, &pid, &tell)?,
    );
    out.insert("meaning".into(), meaning());
    Ok(Value::Object(out))
}

fn configure(c: &mut Store, a: &Value) -> Result<Value, Error> {
    require(c.actor == c.role && c.role == "owner", "denied", "")?;
    let allowed = [
        "project",
        "expected",
        "tickets",
        "limits",
        "waiting",
        "agent",
        "look",
        "faster_checks",
        "tell",
        "approve",
        "ready",
        "hold",
        "authors",
    ];
    require(
        a.as_object()
            .is_some_and(|m| m.keys().all(|k| allowed.contains(&k.as_str()))),
        "invalid_start",
        "",
    )?;
    let p = c.need_value("project", at(a, "project")?)?;
    let pid = at(&p, "id")?.clone();
    let before = record_or(c, KIND, &pid, json!({}))?;
    let expected = get(a, "expected")?;
    require(
        whole(&expected) && eq(at(a, "expected")?, &get_or(&before, "rev", json!(0))?),
        "stale_revision",
        "",
    )?;
    let tickets = at(a, "tickets")?.clone();
    require(MODES.iter().any(|m| is(&tickets, m)), "invalid_start", "")?;
    let waiting = get_or(a, "waiting", json!("leave"))?;
    require(
        is(&waiting, "leave") || is(&waiting, "include"),
        "invalid_start",
        "",
    )?;
    require(
        !truthy(&get(&p, "delivery_lane")?) || is(&tickets, "ask"),
        "lane_approval",
        "Tickets on a delivery lane need their own approval.",
    )?;
    let mut rule = Map::new();
    rule.insert("project".into(), pid.clone());
    rule.insert("tickets".into(), tickets.clone());
    rule.insert(
        "limits".into(),
        limits_of(
            &get_or(a, "limits", json!({}))?,
            &get_or(&before, "limits", limits_default())?,
        )?,
    );
    for k in NAMES {
        let given = match py::get_opt(a, k)? {
            Some(v) => v.clone(),
            None => get_or(&before, k, json!([]))?,
        };
        rule.insert(k.into(), names_of(&given)?);
    }
    let asks = !is(&tickets, "ask");
    let agent = match py::get_opt(a, "agent")? {
        Some(v) => v.clone(),
        None => get(&before, "agent")?,
    };
    if truthy(&agent) && (py::get_opt(a, "agent")?.is_some() || asks) {
        rule.insert(
            "agent".into(),
            super::ticket_prepare::validate(c, &pid, &agent)?,
        );
    } else if truthy(&agent) {
        // Kept for when tickets may start again. It is checked then.
        rule.insert("agent".into(), agent);
    }
    require(
        py::get_opt(a, "look")?.is_none_or(Value::is_boolean),
        "invalid_start",
        "look takes true or false.",
    )?;
    let look = match py::get_opt(a, "look")? {
        Some(v) => v.clone(),
        None => get_or(&before, "look", json!(true))?,
    };
    if !truthy(&look) {
        rule.insert("look".into(), json!(false));
    }
    require(
        py::get_opt(a, "faster_checks")?.is_none_or(Value::is_boolean),
        "invalid_start",
        "faster_checks takes true or false.",
    )?;
    let faster = match py::get_opt(a, "faster_checks")? {
        Some(v) => v.clone(),
        None => get_or(&before, "faster_checks", json!(true))?,
    };
    if !truthy(&faster) {
        rule.insert("faster_checks".into(), json!(false));
    } else if rule.get("agent").is_some_and(truthy)
        && is(&tickets, "everything")
        && !rule.contains_key("look")
        && !super::faster_checks::strict(c, &p)?
    {
        // Only a yes to the preview that says so. One from before did not know of this.
        rule.insert("faster_checks".into(), json!(true));
    }
    let tell = match py::get_opt(a, "tell")? {
        Some(v) => v.clone(),
        None => get(&before, "tell")?,
    };
    if truthy(&tell) && (py::get_opt(a, "tell")?.is_some() || asks) {
        let checked = super::ticket_voice::validate(c, &pid, &Value::Object(rule.clone()), &tell)?;
        if py::get_opt(a, "tell")?.is_some() {
            // A list that was connected later must not keep the owner from changing a limit.
            super::ticket_issue::check(c, &pid, &checked)?;
        }
        rule.insert("tell".into(), checked);
    } else if truthy(&tell) {
        rule.insert("tell".into(), tell);
    }
    let rule = Value::Object(rule);
    require(
        !is(&tickets, "chosen") || truthy(at(&rule, "ready")?),
        "ready_status_required",
        "",
    )?;
    let ready = py::iterate(at(&rule, "ready")?)?;
    require(!meets(&ready, at(&rule, "hold")?)?, "status_conflict", "")?;
    let stamp = json!(now());
    let mut routes = get_or(&before, "routes", json!({}))?;
    let mut since = get_or(&before, "since", json!(0))?;
    let mut included = get_or(&before, "included", json!([]))?;
    if is(&get_or(&before, "tickets", json!("ask"))?, "ask") {
        since = stamp.clone();
        included = json!([]);
        let mut fresh = Map::new();
        for r in c.all("route")? {
            if eq(at(&r, "project")?, &pid)
                && py::within(at(&r, "actions")?, &json!("sync"))?
                && truthy(&get(
                    &record_or(c, "sync", at(&r, "id")?, json!({}))?,
                    "complete",
                )?)
            {
                fresh.insert(py::str(at(&r, "id")?), stamp.clone());
            }
        }
        routes = Value::Object(fresh);
    }
    // What nobody chose while only chosen tickets could start was there before, too.
    let mut everything = if is(&get(&before, "tickets")?, "chosen") && is(&tickets, "everything") {
        stamp.clone()
    } else {
        get_or(&before, "everything_since", json!(0))?
    };
    let include = is(&get(a, "waiting")?, "include");
    if include {
        // Only what the owner has seen on this list. Whatever else was there keeps waiting.
        let mut ids = Vec::new();
        for t in c.all("ticket")? {
            if eq(at(&t, "project")?, &pid)
                && ordinary(&p, &t)?
                && !FINISHED
                    .iter()
                    .any(|x| is(at(&t, "state").unwrap_or(&Value::Null), x))
                && !truthy(&get(&t, "external_closed")?)
            {
                ids.push(at(&t, "id")?.clone());
            }
        }
        sort(&mut ids)?;
        included = json!(ids);
        since = stamp.clone();
        everything = json!(0);
        routes = Value::Object(
            py::iterate(&routes)?
                .into_iter()
                .map(|k| (py::str(&k), stamp.clone()))
                .collect(),
        );
    }
    let mut full = rule.as_object().cloned().unwrap_or_default();
    full.insert("since".into(), since);
    full.insert("routes".into(), routes);
    if truthy(&included) {
        full.insert("included".into(), included.clone());
    }
    if truthy(&everything) {
        full.insert("everything_since".into(), everything);
    }
    if truthy(&get(&rule, "tell")?) {
        let since_told = if truthy(&get(&before, "tell")?) {
            get(&before, "tell_since")?
        } else {
            stamp.clone()
        };
        full.insert("tell_since".into(), since_told);
    }
    let full = Value::Object(full);
    let now_open = if !is(&tickets, "ask") {
        outlook(c, &p, Some(&full))?
    } else {
        Value::Null
    };
    let mut proposal = json!({"project": pid, "revision": get_or(&before, "rev", json!(0))?,
                          "setting": rule, "waiting": waiting,
                          "included": if include { included } else { json!([]) }});
    let found = super::ticket_voice::warnings(c, &pid, &get(&rule, "tell")?)?;
    if truthy(&found) {
        proposal["warnings"] = found;
    }
    let approval = dig(&json!([c.instance, "start.set", proposal]))?;
    if py::get_opt(a, "approve")?.is_none() {
        let most = at(&rule, "limits")?;
        let effect = if is(&tickets, "ask") {
            "Every ticket waits for an approval.".to_string()
        } else {
            let kept = if Usage::new().reported(c)?.iter().any(|x| eq(x, &pid)) {
                " A fifth of that is kept for errors that a tool reports."
            } else {
                ""
            };
            let fills = if truthy(&get(&rule, "agent")?) {
                if rule.get("look").is_some() {
                    " An agent fills in what a ticket leaves out."
                } else {
                    " An agent fills in what a ticket leaves out, and looks at every finished change before it goes out."
                }
            } else {
                " A ticket that leaves something out waits for somebody to add it."
            };
            let faster = if truthy(&get(&rule, "faster_checks")?) {
                " The factory makes the project's own checks faster by itself, one change at a time, and checks as much as before."
            } else {
                ""
            };
            let writes = if truthy(&get(&rule, "tell")?) {
                " The factory writes on the tickets. Whoever can read a ticket can read that, too."
            } else {
                ""
            };
            let issues = super::ticket_issue::effect(c, &get(&rule, "tell")?)?;
            format!(
                "Tickets start without another approval: at most {} and {} seconds of work in 24 hours, {} in cash.{kept}{fills}{faster}{writes}{issues}",
                py::str(at(most, "day_tickets")?),
                py::str(at(most, "day_seconds")?),
                py::str(at(most, "day_cash")?)
            )
        };
        let mut out = Map::new();
        out.insert("applied".into(), json!(false));
        for (k, v) in proposal.as_object().into_iter().flatten() {
            out.insert(k.clone(), v.clone());
        }
        out.insert("now".into(), now_open);
        out.insert("agents".into(), json!(crew(c, &p, &json!(0))?));
        out.insert("meaning".into(), meaning());
        out.insert("approve".into(), json!(approval));
        out.insert("effect".into(), json!(effect));
        return Ok(Value::Object(out));
    }
    require(
        eq(at(a, "approve")?, &json!(approval)),
        "approval_changed",
        "",
    )?;
    let saved = work::put(c, KIND, &pid, &full, Some(at(a, "expected")?))?;
    if !truthy(at(&rule, "hold")?) {
        // Nobody reads the status for this any more.
        for t in c.all("ticket")? {
            if eq(at(&t, "project")?, &pid) {
                mirror(c, &t, false)?;
            }
        }
    }
    let mut out = Map::new();
    out.insert("applied".into(), json!(true));
    out.insert("revision".into(), at(&saved, "rev")?.clone());
    for (k, v) in proposal.as_object().into_iter().flatten() {
        if k != "revision" {
            out.insert(k.clone(), v.clone());
        }
    }
    Ok(Value::Object(out))
}

/// `brief(c, project)`.
pub fn brief(c: &Store, project: &Value) -> Result<Value, Error> {
    Ok(match c.get_value(KIND, project)?.filter(truthy) {
        Some(rule) => json!({"tickets": at(&rule, "tickets")?, "limits": at(&rule, "limits")?}),
        None => json!({"tickets": "ask"}),
    })
}

/// `summary(c)`.
pub fn summary(c: &Store) -> Result<Value, Error> {
    let mut usage = Usage::new();
    let mut out = Map::new();
    for r in c.all(KIND)? {
        let mut stopped = stopped(c, &r)?;
        stopped.truncate(20);
        let used = usage.of(c, at(&r, "project")?)?;
        out.insert(
            py::str(at(&r, "project")?),
            json!({"tickets": at(&r, "tickets")?, "limits": at(&r, "limits")?,
                   "last_day_tickets": used.tickets.len(), "stopped": stopped}),
        );
    }
    Ok(Value::Object(out))
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if op == "start.show" {
        show(c, a)
    } else {
        configure(c, a)
    }
}

#[cfg(test)]
mod tests {
    //! test_error_reports.py's test_what_is_kept_of_a_day, on `Usage::full` alone.
    use super::*;

    /// `full(ticket, limits, used, errors, seconds, cash, again)` of the Python test: the day's
    /// use is made up of named tickets, those of errors first.
    #[allow(clippy::too_many_arguments)]
    fn full(
        c: &Store,
        ticket: &Value,
        limits: &Value,
        used: &Value,
        errors: &Value,
        seconds: f64,
        cash: f64,
        again: bool,
        reported: bool,
    ) -> bool {
        let count = |v: &Value| v["tickets"].as_u64().unwrap() as usize;
        let names: Vec<Value> = (0..count(errors))
            .map(|n| json!(format!("error-{n}")))
            .collect();
        let mut others: Vec<Value> = Vec::new();
        if again {
            others.push(ticket["id"].clone());
        }
        others.extend((0..count(used)).map(|n| json!(format!("other-{n}"))));
        others.truncate(count(used).saturating_sub(names.len()));
        let number = |v: &Value, k: &str| v[k].clone();
        let mut projects = HashMap::new();
        projects.insert(
            "docs".to_string(),
            Used {
                tickets: names.iter().chain(&others).cloned().collect(),
                seconds: number(used, "seconds"),
                cash: number(used, "cash"),
            },
        );
        let mut kept = HashMap::new();
        kept.insert(
            "docs".to_string(),
            Used {
                tickets: names,
                seconds: number(errors, "seconds"),
                cash: number(errors, "cash"),
            },
        );
        let mut usage = Usage {
            projects: Some(projects),
            errors: kept,
            reported: Some(if reported {
                vec![json!("docs")]
            } else {
                vec![]
            }),
        };
        let n = |x: f64| {
            if x.fract() == 0.0 {
                json!(x as i64)
            } else {
                json!(x)
            }
        };
        usage
            .full(c, ticket, limits, &n(seconds), &n(cash), true)
            .unwrap()
    }

    /// What a case says, its limits, the day's use, what errors used of it, the ticket's seconds
    /// and cash, whether it began today already, and whether the day is full for it.
    type Case = (&'static str, Value, Value, Value, f64, f64, bool, bool);

    #[test]
    fn what_is_kept_of_a_day() {
        let (_home, c) = super::super::testkit::store(&json!([]), &json!([]), &json!([]), 4);
        let nothing = json!({"tickets": 0, "seconds": 0, "cash": 0});
        let large = json!({"day_tickets": 20, "day_seconds": 28800, "day_cash": 10});
        let error = json!({"id": "MW-e", "project": "docs", "episode": "ep-1"});
        let other = json!({"id": "MW-o", "project": "docs"});
        let with = |base: &Value, more: Value| py::merge(base, more);
        let cases: Vec<Case> = vec![
            (
                "sixteen of twenty tickets are for everybody",
                large.clone(),
                json!({"tickets": 15}),
                nothing.clone(),
                900.0,
                0.0,
                false,
                false,
            ),
            (
                "four are kept",
                large.clone(),
                json!({"tickets": 16}),
                nothing.clone(),
                900.0,
                0.0,
                false,
                true,
            ),
            (
                "one of them is used",
                large.clone(),
                json!({"tickets": 16}),
                with(&nothing, json!({"tickets": 1})),
                900.0,
                0.0,
                false,
                false,
            ),
            (
                "more than four are used",
                large.clone(),
                json!({"tickets": 19}),
                with(&nothing, json!({"tickets": 6})),
                900.0,
                0.0,
                false,
                false,
            ),
            (
                "a ticket that began today is no further one",
                large.clone(),
                json!({"tickets": 16}),
                nothing.clone(),
                900.0,
                0.0,
                true,
                false,
            ),
            (
                "a fifth of the time",
                large.clone(),
                json!({"tickets": 1, "seconds": 22140}),
                nothing.clone(),
                900.0,
                0.0,
                false,
                false,
            ),
            (
                "no second more",
                large.clone(),
                json!({"tickets": 1, "seconds": 22141}),
                nothing.clone(),
                900.0,
                0.0,
                false,
                true,
            ),
            (
                "errors worked already",
                large.clone(),
                json!({"tickets": 1, "seconds": 22141}),
                with(&nothing, json!({"seconds": 1})),
                900.0,
                0.0,
                false,
                false,
            ),
            (
                "a fifth of the money",
                large.clone(),
                json!({"tickets": 1, "cash": 7}),
                nothing.clone(),
                900.0,
                1.0,
                false,
                false,
            ),
            (
                "no more of it",
                large.clone(),
                json!({"tickets": 1, "cash": 7.5}),
                nothing.clone(),
                900.0,
                1.0,
                false,
                true,
            ),
            (
                "errors cost something already",
                large.clone(),
                json!({"tickets": 1, "cash": 7.5}),
                with(&nothing, json!({"cash": 0.5})),
                900.0,
                1.0,
                false,
                false,
            ),
            (
                "what costs nothing takes none of it",
                large.clone(),
                json!({"tickets": 1, "cash": 9}),
                nothing.clone(),
                900.0,
                0.0,
                false,
                false,
            ),
            (
                "in a short day there is time for one error",
                with(&large, json!({"day_seconds": 3600})),
                json!({"tickets": 1, "seconds": 1801}),
                nothing.clone(),
                900.0,
                0.0,
                false,
                true,
            ),
            (
                "and for others until then",
                with(&large, json!({"day_seconds": 3600})),
                json!({"tickets": 1, "seconds": 1800}),
                nothing.clone(),
                900.0,
                0.0,
                false,
                false,
            ),
            (
                "one of two tickets",
                with(&large, json!({"day_tickets": 2})),
                json!({"tickets": 1}),
                nothing.clone(),
                900.0,
                0.0,
                false,
                true,
            ),
            (
                "the first one always starts",
                with(&large, json!({"day_tickets": 1})),
                json!({}),
                nothing.clone(),
                900.0,
                0.0,
                false,
                false,
            ),
            (
                "also when it needs the whole day",
                with(&large, json!({"day_seconds": 900})),
                json!({}),
                nothing.clone(),
                900.0,
                0.0,
                false,
                false,
            ),
            (
                "also after an error",
                with(&large, json!({"day_seconds": 3600})),
                json!({"tickets": 1, "seconds": 100}),
                with(&nothing, json!({"tickets": 1, "seconds": 100})),
                3400.0,
                0.0,
                false,
                false,
            ),
            (
                "also when it goes on",
                with(&large, json!({"day_seconds": 1200})),
                json!({"tickets": 1, "seconds": 300}),
                nothing.clone(),
                900.0,
                0.0,
                true,
                false,
            ),
        ];
        for (what, limits, used, errors, seconds, cash, again, stops) in cases {
            let used = with(&nothing, used);
            assert_eq!(
                full(
                    &c, &other, &limits, &used, &errors, seconds, cash, again, true
                ),
                stops,
                "{what}"
            );
            assert!(
                !full(
                    &c, &error, &limits, &used, &errors, seconds, cash, false, true
                ),
                "{what}: the error"
            );
        }
        // However much errors have used, nothing goes beyond what the owner allowed for the day.
        for (used, errors, cash) in [
            (json!({"tickets": 20}), json!({"tickets": 6}), 0.0),
            (
                json!({"tickets": 8, "seconds": 28000}),
                json!({"tickets": 7, "seconds": 9000}),
                0.0,
            ),
            (
                json!({"tickets": 8, "cash": 10}),
                json!({"tickets": 7, "cash": 5}),
                1.0,
            ),
        ] {
            for ticket in [&other, &error] {
                let (used, errors) = (with(&nothing, used.clone()), with(&nothing, errors.clone()));
                assert!(
                    full(&c, ticket, &large, &used, &errors, 900.0, cash, false, true),
                    "{used} {}",
                    ticket["id"]
                );
            }
        }
        // Nobody can report an error here any more, so nothing is kept.
        let used = with(&nothing, json!({"tickets": 19}));
        assert!(!full(
            &c, &other, &large, &used, &nothing, 900.0, 0.0, false, false
        ));
    }
}
