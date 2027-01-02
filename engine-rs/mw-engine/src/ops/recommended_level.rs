//! `engine/recommended_level.py`: recommend how much must be checked before a release. The owner
//! chooses, and choosing nothing changes nothing.
//!
//! `save` belongs to an examination (`guardrail_look`, which Python serves); the report reads the
//! rest.

use super::guardrail_answers as answers;
use crate::py;
use mw_store::{Error, Store};
use serde_json::{Map, Value, json};
use std::collections::{BTreeSet, HashMap};

pub const KIND: &str = "guardrail_stakes";
pub const HANDLES: [(&str, &str); 5] = [
    ("money", "moves or records money"),
    ("health", "keeps health records"),
    (
        "regulated",
        "has to prove to somebody outside that it was checked",
    ),
    ("personal_data", "keeps personal details"),
    ("identity", "decides who gets in"),
];
const STRICT: [&str; 3] = ["money", "health", "regulated"];
/// A word in a file name is a reason to look, not an answer. It can only make the advice stricter.
const GUESSED: [&str; 1] = ["money"];
const NEEDS: [(&str, &str); 3] = [
    (
        "running.alarms",
        "Nobody can show that an error in production would be noticed.",
    ),
    (
        "running.cause",
        "Nobody can show that the cause of an error could be found.",
    ),
    (
        "shipping.undo",
        "Nobody can show that undoing a release has really been tried.",
    ),
];
const ORDER: [&str; 3] = ["prototype", "standard", "regulated"];

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

/// `_handles(c, p)`: what still holds. A claim whose lines are all gone has to be looked at again.
fn handles(c: &Store, p: &Value) -> Result<Map<String, Value>, Error> {
    let record = c
        .get_value(KIND, py::at(p, "id")?)?
        .unwrap_or_else(|| json!({}));
    let empty = json!({});
    let Value::Object(record) = py::get(&record, "handles", &empty)?.clone() else {
        return Err(Error::raised("AttributeError"));
    };
    let pins = answers::pins(p)?;
    let mut cited = BTreeSet::new();
    for row in record.values() {
        for i in py::iterate(py::at(row, "evidence")?)? {
            let (repo, path) = (py::at(&i, "repo")?, py::at(&i, "path")?);
            match (repo.as_str(), path.as_str()) {
                (Some(a), Some(b)) => {
                    cited.insert((a.to_string(), b.to_string()));
                }
                _ => return Err(Error::raised("TypeError")),
            }
        }
    }
    let (found, unreadable) = answers::lines(p, &pins, &cited)?;
    let places = answers::places(found, unreadable);
    let mut result = Map::new();
    for (what, row) in record {
        let mut items = Vec::new();
        for i in py::iterate(py::at(&row, "evidence")?)? {
            items.push(answers::observe(
                &i,
                &pins,
                &places,
                &[],
                &HashMap::new(),
                &[],
                &Vec::new(),
            )?);
        }
        if items.is_empty() || items.iter().any(|i| !is(&i["status"], "gone")) {
            result.insert(what, py::merge(&row, json!({ "evidence": items })));
        }
    }
    Ok(result)
}

/// `_shown(name, question)`: whether the answer supports waiting for a check. Written down is not
/// the same as tried.
fn shown(name: &str, question: Option<&Value>) -> Result<bool, Error> {
    let Some(question) = question.filter(|q| py::truthy(q)) else {
        return Ok(false);
    };
    if !is(py::at(question, "state")?, "covered") {
        return Ok(false);
    }
    if name != "shipping.undo" {
        return Ok(true);
    }
    let said = py::get(question, "said", &Value::Null)?;
    let empty = json!({});
    let said = if py::truthy(said) { said } else { &empty };
    if is(py::get(said, "state", &Value::Null)?, "covered") {
        let standing = py::at(said, "standing")?;
        if ["agrees", "unchecked", "unconfirmed"]
            .iter()
            .any(|s| is(standing, s))
        {
            return Ok(true);
        }
    }
    // A person's word is in `said`. What a vendor says its product can do is no try either.
    for i in py::iterate(py::at(question, "evidence")?)? {
        if is(py::at(&i, "status")?, "holds")
            && (is(py::at(&i, "kind")?, "run") || is(py::at(&i, "kind")?, "factory"))
        {
            return Ok(true);
        }
    }
    Ok(false)
}

fn rank(level: &Value) -> Result<usize, Error> {
    ORDER
        .iter()
        .position(|o| is(level, o))
        .ok_or_else(|| Error::raised("ValueError"))
}

/// `recommend(c, p, areas, risks)`.
pub fn recommend(
    c: &Store,
    p: &Value,
    areas: &Value,
    risks: &BTreeSet<String>,
) -> Result<Value, Error> {
    let entry = super::assurance::stored(c, p)?;
    let chosen = match super::assurance::settings_of(c, p)? {
        Some(s) if py::truthy(&s) => py::get(&s, "tier", &Value::Null)?.clone(),
        _ => Value::Null,
    };
    let Value::Object(areas) = areas else {
        return Err(Error::raised("AttributeError"));
    };
    let mut questions: Vec<(Value, Value)> = Vec::new();
    let mut put = |key: Value, q: Value| match questions.iter_mut().find(|(k, _)| py::eq(k, &key)) {
        Some(slot) => slot.1 = q,
        None => questions.push((key, q)),
    };
    let mut all = Vec::new();
    for area in areas.values() {
        for q in py::iterate(py::at(area, "questions")?)? {
            py::hashable(py::at(&q, "id")?)?;
            put(py::at(&q, "id")?.clone(), q.clone());
            all.push(q);
        }
    }
    // A project may have put its own question in the place of one of these.
    let mut latest: Vec<(Value, Value)> = Vec::new();
    for q in all {
        let id = q["id"].clone();
        match latest.iter_mut().find(|(k, _)| py::eq(k, &id)) {
            Some(slot) => slot.1 = q,
            None => latest.push((id, q)),
        }
    }
    for (_, q) in latest {
        let replaces = py::get(&q, "replaces", &Value::Null)?.clone();
        if py::truthy(&replaces) {
            py::hashable(&replaces)?;
            put(replaces, q);
        }
    }
    let question = |name: &str| questions.iter().find(|(k, _)| is(k, name)).map(|(_, q)| q);
    let handles = handles(c, p)?;
    let applies: Vec<&str> = HANDLES
        .iter()
        .map(|(w, _)| *w)
        .filter(|w| {
            handles
                .get(*w)
                .and_then(|h| h.get("applies"))
                .is_some_and(py::truthy)
        })
        .collect();
    let guessed: Vec<&str> = GUESSED
        .iter()
        .copied()
        .filter(|r| risks.contains(*r) && !handles.contains_key(*r))
        .collect();
    let mut missing = Vec::new();
    for (name, says) in NEEDS {
        if !shown(name, question(name))? {
            missing.push(json!({"question": name, "says": says}));
        }
    }
    let unknown: Vec<&str> = HANDLES
        .iter()
        .map(|(w, _)| *w)
        .filter(|w| !handles.contains_key(*w))
        .collect();
    let mut because = Vec::new();
    for what in &applies {
        let text = HANDLES
            .iter()
            .find(|(w, _)| w == what)
            .map_or("", |(_, t)| *t);
        because.push(json!({
            "what": what, "says": format!("This project {text}."),
            "why": py::at(&handles[*what], "why")?, "evidence": py::at(&handles[*what], "evidence")?,
        }));
    }
    let level: Option<&str> = if applies.iter().any(|w| STRICT.contains(w)) {
        Some("regulated")
    } else if !guessed.is_empty() {
        for what in &guessed {
            let text = HANDLES
                .iter()
                .find(|(w, _)| w == what)
                .map_or("", |(_, t)| *t);
            because.push(json!({
                "what": what, "guess": true,
                "says": format!("File or goal names suggest that this project {text}. Nobody has confirmed it."),
            }));
        }
        Some("regulated")
    } else if !missing.is_empty() || !unknown.is_empty() {
        None
    } else if !applies.is_empty() {
        Some("standard")
    } else {
        Some("prototype")
    };
    let mut result = json!({
        "level": level, "because": because, "missing": missing, "not_examined": unknown,
        "chosen": chosen, "owner": "human",
        "covers": "Checks that the factory runs. The project's own pipeline changes only through a ticket.",
    });
    if level.is_none() {
        result["until_then"] =
            json!("Run every check before a release. That is what happens when nothing is chosen.");
    }
    let empty = json!({});
    let entry_value = entry.clone().unwrap_or_else(|| json!({}));
    let settings = py::get(&entry_value, "settings", &Value::Null)?;
    let settings = if py::truthy(settings) {
        settings.clone()
    } else {
        empty.clone()
    };
    let waits = if py::truthy(&chosen) {
        let mut any = false;
        let Value::Object(placement) = py::get(&settings, "placement", &empty)? else {
            return Err(Error::raised("AttributeError"));
        };
        for row in placement.values() {
            if !is(py::get(row, "mode", &Value::Null)?, "blocking") {
                any = true;
                break;
            }
        }
        any
    } else {
        false
    };
    let looser = py::truthy(&chosen)
        && match level {
            None => waits,
            Some(level) => rank(&chosen)? < rank(&json!(level))?,
        };
    if looser {
        result["looser_than_recommended"] = json!(true);
    }
    if let Some(level) = level
        && (looser || !entry.as_ref().is_some_and(py::truthy))
    {
        // This only previews. The owner approves what the preview returns. A stricter choice is
        // left alone.
        let mut keep = vec!["obligations", "classes"];
        if level != "regulated" {
            keep.push("placement");
        }
        let mut kept = Map::new();
        for k in keep {
            if let Some(v) = settings.get(k) {
                kept.insert(k.to_string(), v.clone());
            }
        }
        kept.insert("tier".into(), json!(level));
        result["preview"] = json!({"op": "assurance.configure", "args": {
            "project": py::at(p, "id")?, "expected": py::get(&entry_value, "rev", &json!(0))?,
            "settings": kept,
        }});
    }
    Ok(result)
}

/// `ready(c, p, areas, risks)`: the report still answers when this part cannot be read.
pub fn ready(
    c: &Store,
    p: &Value,
    areas: &Value,
    risks: &BTreeSet<String>,
) -> Result<Value, Error> {
    match recommend(c, p, areas, risks) {
        Ok(v) => Ok(v),
        Err(e) if answers::unreadable(&e) => {
            let code = if py::is_error(&e) {
                e.code.clone()
            } else {
                "source_unavailable".into()
            };
            Ok(json!({"level": null, "unavailable": code}))
        }
        Err(e) => Err(e),
    }
}
