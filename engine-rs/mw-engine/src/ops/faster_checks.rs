//! `engine/faster_checks.py`, in part: the factory picks a change to a project's own checks by
//! itself, and sees later whether it was worth it.
//!
//! Rust has what `start.show` and `start.set` read: `setting`, `strict` and `summary`. The rest
//! (`schedule`, which picks, follows and measures) runs in the tick, which is Python's
//! (`work::tick_routes`). Where `summary` would read the check history (`_rests` after two
//! measured picks that were not worth it), the request routes to Python before any effect
//! (`ROUTE`, engine-rs/routed.json): check_history is not ported yet.

use super::guardrail_answers as answers;
use super::guardrail_corrections as corrections;
use super::guardrail_questions::RESULTS;
use super::{assurance, second_look};
use crate::py;
use mw_core::digest;
use mw_store::{Error, Store, now};
use serde_json::{Map, Value, json};

/// The name of this module's routed change.
pub const ROUTE: &str = "faster_checks";
pub const KIND: &str = "faster_checks";

/// `WHY`: why the factory picks nothing here, or why a pick was dropped.
fn why_text(why: &str) -> Option<&'static str> {
    Some(match why {
        "no_agent" => "start.set names no agent for this project",
        "ask" => "tickets need their own approval here",
        "chosen" => "only chosen tickets start here",
        "off" => "start.set has look false",
        "faster_off" => "start.set has faster_checks false",
        "regulated" => {
            "the level regulated wants a proof that no check was removed. Pick one yourself with guardrail.choose"
        }
        "not_asked" => {
            "nobody has said yes to this here yet. Send start.set again and approve its preview"
        }
        "needs_a_person" => "it needs somebody's decision",
        "unclear" => "another agent could not see whether as much is checked as before",
        "attempt_limit" => "the agents did not manage it",
        "stuck" => "nothing came of it in time",
        "pipeline_closed" => "it changes files that the code host does not let the factory change",
        "tries_used_up" => "the agent that gets tickets ready could not describe it",
        "not_approved" => "the agent in start.set may not be used any more",
        "not_worth_it" => "the last two saved less time than they took",
        _ => return None,
    })
}

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(v, key)
}

fn get(v: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_default(v, key, &Value::Null)?.clone())
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

/// `setting(c, project)`: why the factory picks nothing here. None when it does.
pub fn setting(c: &Store, project: &Value) -> Result<Option<&'static str>, Error> {
    let (rule, why) = second_look::setting(c, project)?;
    if why.is_some() {
        return Ok(why);
    }
    Ok(if !py::eq(at(&rule, "tickets")?, &json!("everything")) {
        Some("chosen")
    } else if get(&rule, "faster_checks")? == json!(false) {
        Some("faster_off")
    } else if strict(c, &c.need_value("project", project)?)? {
        Some("regulated")
    } else if py::truthy(&get(&rule, "faster_checks")?) {
        None
    } else {
        Some("not_asked")
    })
}

/// `strict(c, p)`: this level wants a proof that no check was removed. The factory has only
/// another agent's word for it.
pub fn strict(c: &Store, p: &Value) -> Result<bool, Error> {
    if !assurance::stored(c, p)?.is_some_and(|r| py::truthy(&r)) {
        return Ok(false);
    }
    let settings = assurance::settings_of(c, p)?
        .filter(py::truthy)
        .unwrap_or_else(|| json!({}));
    let tier = get(&settings, "tier")?;
    Ok(!(is(&tier, "prototype") || is(&tier, "standard")))
}

/// Whether `schedule` has something to do in this tick: a project that is due, or whose picked
/// change came back, and where the factory may pick or has picked before. Python does it.
pub fn scheduled(c: &Store) -> Result<bool, Error> {
    let system = c.need("system", "instance")?;
    if !py::truthy(at(&system, "autonomous")?) || py::truthy(at(&system, "paused")?) {
        return Ok(false);
    }
    for rule in c.all(super::ticket_start::KIND)? {
        let project = at(&rule, "project")?;
        let row = c.get_id(KIND, project)?.unwrap_or_else(|| json!({}));
        let zero = json!(0);
        let due =
            py::le(py::get_default(&row, "due", &zero)?, &json!(now()))? || came_back(c, &row)?;
        if due && (py::truthy(&get(&row, "picks")?) || setting(c, project)?.is_none()) {
            return Ok(true);
        }
    }
    Ok(false)
}

/// `_came_back(c, row)`: a try ended.
fn came_back(c: &Store, row: &Value) -> Result<bool, Error> {
    for x in py::iterate(py::get_default(row, "picks", &json!([]))?)? {
        if py::truthy(&get(&x, "end")?) || py::truthy(&get(&x, "done")?) {
            continue;
        }
        if let Some(t) = c.get_id("ticket", at(&x, "ticket")?)?
            && py::truthy(&t)
            && py::eq(at(&t, "state")?, &json!("repair"))
            && !py::truthy(&get(&t, "attempt")?)
        {
            return Ok(true);
        }
    }
    Ok(false)
}

/// `_offers(c, p)`: what the examining agent offers for the checks, each with the answer it
/// belongs to and its mark.
fn offers(c: &Store, p: &Value) -> Result<Vec<(Value, Value, String)>, Error> {
    let mut found = Vec::new();
    // `sorted(RESULTS, key=lambda name: name != "shipping.keeps-up")`.
    let mut names: Vec<&str> = RESULTS.to_vec();
    names.sort_by_key(|name| *name != "shipping.keeps-up");
    for name in names {
        let key = answers::key(at(p, "id")?, &json!(name))?;
        let record = corrections::recall(c, c.get_id(answers::KIND, &json!(key))?)?
            .filter(py::truthy)
            .unwrap_or_else(|| json!({}));
        let state = get(&record, "state")?;
        if !(is(&state, "missing") || is(&state, "partial")) {
            continue;
        }
        let options = py::get_default(&record, "options", &json!([]))?.clone();
        for offer in py::iterate(&options)? {
            let mark = mark(&offer)?;
            found.push((record.clone(), offer, mark));
        }
    }
    Ok(found)
}

/// `_mark(offer)`.
fn mark(offer: &Value) -> Result<String, Error> {
    digest(&json!([at(offer, "title")?, at(offer, "tradeoffs")?]))
        .map_err(|_| Error::raised("ValueError"))
}

/// `_free(offer)`: it costs nothing and keeps every check.
fn free(offer: &Value) -> Result<bool, Error> {
    Ok(py::eq(at(offer, "spending")?, &json!("none")) && is(&get(offer, "effect")?, "same"))
}

/// `_rests(c, p, picks)`: whether the last two were not worth it, and no repository waits
/// clearly longer since. That last part reads the check history, which is Python's.
fn rests(picks: &[Value]) -> Result<bool, Error> {
    let mut measured = Vec::new();
    for x in picks {
        if py::eq(at(x, "end")?, &json!("measured")) {
            measured.push(x);
        }
    }
    let last = &measured[measured.len().saturating_sub(2)..];
    if last.len() < 2 {
        return Ok(false);
    }
    for x in last {
        if py::truthy(at(x, "worth_it")?) {
            return Ok(false);
        }
    }
    Err(crate::routed(ROUTE))
}

/// `summary(c, project)`: for `start.show`, what was picked, what it brought, and what was left
/// for a person.
pub fn summary(c: &Store, project: &Value) -> Result<Value, Error> {
    let p = c.need_value("project", project)?;
    let row = c.get_id(KIND, project)?.unwrap_or_else(|| json!({}));
    let picks = py::iterate(py::get_default(&row, "picks", &json!([]))?)?;
    let mut why = setting(c, project)?;
    if why.is_none() {
        let mut ended = true;
        for x in &picks {
            if !py::truthy(&get(x, "end")?) {
                ended = false;
                break;
            }
        }
        if ended && rests(&picks)? {
            why = Some("not_worth_it");
        }
    }
    let mut tried = Vec::new();
    for x in &picks {
        let offer = at(x, "offer")?;
        py::hashable(offer)?;
        tried.push(offer.clone());
    }
    let mut left = Vec::new();
    for (_, offer, mark) in offers(c, &p)? {
        if !free(&offer)? && !tried.iter().any(|t| py::eq(t, &json!(mark))) {
            let why = if !py::eq(at(&offer, "spending")?, &json!("none")) {
                "it costs money or does not say"
            } else {
                "it would check less before a release"
            };
            left.push(json!({"title": at(&offer, "title")?, "why": why}));
        }
    }
    let shown = [
        "title",
        "ticket",
        "at",
        "before",
        "after",
        "saved_minutes_a_week",
        "worth_it",
        "why",
    ];
    let mut picked = Vec::new();
    for x in &picks[picks.len().saturating_sub(5)..] {
        let mut entry = Map::new();
        for k in shown {
            let v = get(x, k)?;
            if v.is_null() {
                continue;
            }
            let v = if k == "why" {
                py::hashable(&v)?;
                match v.as_str().and_then(why_text) {
                    Some(text) => json!(text),
                    None => v,
                }
            } else {
                v
            };
            entry.insert(k.into(), v);
        }
        let end = get(x, "end")?;
        let state = if py::truthy(&end) {
            end
        } else if py::truthy(&get(x, "done")?) {
            json!("landed")
        } else {
            json!("open")
        };
        entry.insert("state".into(), state);
        picked.push(Value::Object(entry));
    }
    let mut out = Map::new();
    out.insert("on".into(), json!(why.is_none()));
    if let Some(why) = why {
        out.insert("why".into(), json!(why_text(why)));
    }
    let problem = get(&row, "problem")?;
    if py::truthy(&problem) {
        out.insert("problem".into(), problem);
    }
    out.insert("picked".into(), json!(picked));
    out.insert("left_for_a_person".into(), json!(left));
    Ok(Value::Object(out))
}
