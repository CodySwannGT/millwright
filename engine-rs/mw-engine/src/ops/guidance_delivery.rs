//! Port of `engine/guidance_delivery.py`: select optional advice. Authority, acceptance and mandate
//! never pass through this module. Helper only: `quality.handle` serves `guidance.selection` through
//! `inspect`, `quality.validate` checks `settings`, and `agents` (not in Rust yet) calls `select` and
//! `confirm`.

use super::knowledge::words;
use crate::py;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn sql(e: rusqlite::Error) -> Error {
    py::sql_error(e)
}

/// `settings(policy)`: the delivery mode and byte limit.
pub fn settings(policy: &Value) -> Result<(String, i64), Error> {
    let empty = json!({});
    let option = py::get(policy, "guidance", &empty)?;
    let ok = match option {
        Value::Object(m) => m.keys().all(|k| k == "mode" || k == "bytes"),
        _ => false,
    };
    require(ok, "invalid_guidance", "")?;
    let shadow = json!("shadow");
    let default_limit = json!(8192);
    let mode = py::get(option, "mode", &shadow)?;
    let limit = py::get(option, "bytes", &default_limit)?;
    let mode_ok = py::eq(mode, &json!("shadow")) || py::eq(mode, &json!("bounded"));
    // `type(limit) is int`: bools are not ints here, and floats never are.
    let limit_ok = match limit {
        Value::Number(n) => n.as_i64().is_some_and(|l| (2..=65536).contains(&l)),
        _ => false,
    };
    require(mode_ok && limit_ok, "invalid_guidance", "")?;
    let mode = mode.as_str().unwrap_or_default().to_string();
    Ok((mode, limit.as_i64().unwrap_or_default()))
}

/// The SQL text Python binds for `ticket.get("area")` when it is a string, `''` otherwise.
fn area_text(area: Option<&Value>) -> String {
    match area {
        Some(Value::String(s)) => s.clone(),
        _ => String::new(),
    }
}

/// `eligible(c, ticket, profile)`: the active lessons for this project, profile and area, in rowid
/// order. Also installs the index on existing authorities.
pub fn eligible(c: &Store, ticket: &Value, profile: &Value) -> Result<Vec<Value>, Error> {
    // Also install the index on existing authorities. Keep legacy non-text areas
    // in the global bucket and apply the original equality test below.
    c.db()
        .execute(
            "
        create index if not exists active_lessons on records(
            json_extract(data,'$.project'), json_extract(data,'$.profile'),
            case when json_type(data,'$.area')='text' then json_extract(data,'$.area') else '' end
        ) where kind='lesson' and json_extract(data,'$.active')=1
    ",
            [],
        )
        .map_err(sql)?;
    let area = py::get_opt(ticket, "area")?;
    let project = py::sql_param(py::item(ticket, "project")?)?;
    let profile = py::sql_param(profile)?;
    let mut stmt = c
        .db()
        .prepare(
            "
        select data from records indexed by active_lessons
        where kind='lesson' and json_extract(data,'$.active')=1
          and json_extract(data,'$.project')=? and json_extract(data,'$.profile')=?
          and (case when json_type(data,'$.area')='text' then json_extract(data,'$.area') else '' end)
              in ('', ?) order by rowid
    ",
        )
        .map_err(sql)?;
    let rows = stmt
        .query_map(rusqlite::params![project, profile, area_text(area)], |r| {
            r.get::<_, String>(0)
        })
        .map_err(sql)?;
    let none = Value::Null;
    let area = area.unwrap_or(&none);
    let mut out = Vec::new();
    for row in rows {
        let lesson = mw_store::stored(&row.map_err(sql)?)?;
        let own = py::get(&lesson, "area", &none)?;
        if !py::truthy(own) || py::eq(py::item(&lesson, "area")?, area) {
            out.push(lesson);
        }
    }
    Ok(out)
}

/// One ranked lesson: `((-exact, -hits, not area, id), size, revision)`.
#[derive(Debug, Clone)]
pub struct Ranked {
    pub exact: bool,
    pub hits: usize,
    pub global: bool,
    pub id: String,
    pub size: usize,
    pub revision: Value,
}

impl Ranked {
    /// Python's tuple order. Lesson ids are distinct record ids, so `size` and `revision` never
    /// decide; they are compared as Python would for completeness.
    fn order(&self, other: &Ranked) -> Ordering {
        other
            .exact
            .cmp(&self.exact)
            .then(other.hits.cmp(&self.hits))
            .then(self.global.cmp(&other.global))
            .then(self.id.cmp(&other.id))
            .then(self.size.cmp(&other.size))
            .then(py::cmp(&self.revision, &other.revision).unwrap_or(Ordering::Equal))
    }
}

/// What `plan` returns: the lessons shadow mode sends, the ranking, the selected `{id: revision}`
/// in rank order, and the summary.
pub struct Plan {
    pub original: Vec<Value>,
    pub ranked: Vec<Ranked>,
    pub selected: Map<String, Value>,
    pub summary: Value,
}

/// `str.split()` words as a set.
fn word_set(s: &str) -> Vec<&str> {
    let mut out: Vec<&str> = Vec::new();
    for w in py::split(s) {
        if !out.contains(&w) {
            out.push(w);
        }
    }
    out
}

/// `plan(work, lessons, mode, limit)`. `lessons` runs where Python first iterates its generator,
/// after the work's own words are read.
pub fn plan(
    work: &Value,
    lessons: impl FnOnce() -> Result<Vec<Value>, Error>,
    mode: &str,
    limit: &Value,
) -> Result<Plan, Error> {
    let title = words(py::item(work, "title")?);
    let acceptance = words(py::item(work, "acceptance")?);
    let mut terms = word_set(&title);
    for w in py::split(&acceptance) {
        if !terms.contains(&w) {
            terms.push(w);
        }
    }
    let (mut ranked, mut original) = (Vec::new(), Vec::new());
    let mut total: usize = 1;
    let none = Value::Null;
    for lesson in lessons()? {
        let text = py::item(&lesson, "instruction")?;
        // ASCII JSON string and its separator
        let size = canonical(text)
            .map_err(|_| Error::raised("ValueError"))?
            .chars()
            .count()
            + 1;
        total += size;
        if mode == "shadow" {
            original.push(lesson.clone());
        }
        let evidence = [words(py::item(&lesson, "case")?), words(text)];
        let exact = !title.is_empty()
            && evidence
                .iter()
                .any(|part| format!(" {part} ").contains(&format!(" {title} ")));
        let joined = evidence.join(" ");
        let hits = word_set(&joined)
            .iter()
            .filter(|w| terms.contains(w))
            .count();
        let global = !py::truthy(py::get(&lesson, "area", &none)?);
        let id = match py::item(&lesson, "id")? {
            Value::String(s) => s.clone(),
            _ => return Err(Error::new(FALLBACK, "lesson id that is not a string")),
        };
        ranked.push(Ranked {
            exact,
            hits,
            global,
            id,
            size,
            revision: py::item(&lesson, "rev")?.clone(),
        });
    }

    // Only compact sort keys persist for the entire eligible set in bounded mode.
    let mut selected = Map::new();
    let mut used: usize = 1;
    ranked.sort_by(Ranked::order);
    for r in &ranked {
        if py::le(&json!(used + r.size), limit)? {
            selected.insert(r.id.clone(), r.revision.clone());
            used += r.size;
        }
    }
    let items: Vec<Value> = selected.iter().map(|(k, v)| json!([k, v])).collect();
    let summary = json!({
        "version": 1, "mode": mode, "limit": limit, "matched": ranked.len(),
        "proposed": selected.len(), "eligible_bytes": total.max(2), "proposed_bytes": used.max(2),
        "proposed_sha256": hash(&Value::Array(items))?,
    });
    Ok(Plan {
        original,
        ranked,
        selected,
        summary,
    })
}

/// What `select` returns: the lessons to send, the proposal `{id: revision}` and its summary.
pub type Selection = (Vec<Value>, Map<String, Value>, Value);

/// `select(c, ticket, work)`.
pub fn select(c: &Store, ticket: &Value, work: &Value) -> Result<Selection, Error> {
    let profile = py::item(py::item(ticket, "route")?, "profile")?.clone();
    let project = c.need_value("project", py::item(ticket, "project")?)?;
    let (mode, limit) = settings(py::item(&project, "policy")?)?;
    let found = plan(work, || eligible(c, ticket, &profile), &mode, &json!(limit))?;
    let mut summary = found.summary;
    summary["through"] = max_seq(c)?;
    let sent = if mode == "shadow" {
        found.original
    } else {
        found
            .selected
            .keys()
            .map(|key| c.need("lesson", key))
            .collect::<Result<_, _>>()?
    };
    Ok((sent, found.selected, summary))
}

fn max_seq(c: &Store) -> Result<Value, Error> {
    let seq: Option<i64> = c
        .db()
        .query_row("select max(seq) from events", [], |r| r.get(0))
        .map_err(sql)?;
    Ok(seq.map_or(Value::Null, |s| json!(s)))
}

/// `json.loads(text)` for stored JSON, with Python's exception names.
fn loads(bytes: &[u8]) -> Result<Value, Error> {
    match crate::py::json::loads(bytes) {
        Ok(v) => Ok(v),
        Err(crate::py::json::Loads::Invalid(name)) => Err(Error::raised(name)),
        Err(crate::py::json::Loads::Unrepresentable) => {
            Err(Error::new(FALLBACK, "JSON outside Rust's range"))
        }
    }
}

/// `inspect(c, args)`: rebuild a ranked page on demand from history instead of logging exclusions
/// at launch.
pub fn inspect(c: &Store, args: &Value) -> Result<Value, Error> {
    let zero = json!(0);
    let start = py::get(args, "offset", &zero)?;
    // `type(start) is int and start >= 0`; an int beyond 64 bits pages past the end.
    let start: u64 = match start {
        Value::Number(n) if n.is_u64() => n.as_u64().unwrap_or_default(),
        _ => return Err(Error::new("invalid_offset", "")),
    };
    let attempt = c.need_value("attempt", py::item(args, "attempt")?)?;
    let none = Value::Null;
    let saved = py::get(&attempt, "guidance_selection", &none)?.clone();
    require(
        py::truthy(&saved) && py::eq(py::item(&saved, "version")?, &json!(1)),
        "selection_unavailable",
        "",
    )?;
    let through = py::item(&saved, "through")?.clone();
    let row: Option<String> = {
        let mut stmt = c
            .db()
            .prepare(
                "
        select data from events where kind='ticket' and id=? and seq<=? order by seq desc limit 1
    ",
            )
            .map_err(sql)?;
        let mut rows = stmt
            .query(rusqlite::params![
                py::sql_param(py::item(&attempt, "ticket")?)?,
                py::sql_param(&through)?
            ])
            .map_err(sql)?;
        match rows.next().map_err(sql)? {
            Some(r) => Some(r.get::<_, String>(0).map_err(sql)?),
            None => None,
        }
    };
    // `None[0]` raises TypeError when the ticket has no event at that point.
    let row = row.ok_or_else(|| Error::raised("TypeError"))?;
    let ticket = py::item(&loads(row.as_bytes())?, "body")?.clone();
    require(
        py::eq(py::item(&ticket, "project")?, py::item(args, "project")?),
        "project_scope",
        "",
    )?;
    let profile = py::item(py::item(&attempt, "route")?, "profile")?.clone();
    let context = match py::item(&attempt, "context")? {
        Value::String(s) => s.clone(),
        _ => return Err(Error::raised("TypeError")),
    };
    let work = py::item(&loads(&c.read_artifact(&context)?)?, "work")?.clone();

    let historical = || -> Result<Vec<Value>, Error> {
        let mut stmt = c
            .db()
            .prepare(
                "
            select data from events where seq in (
                select max(seq) from events where kind='lesson' and seq<=? group by id
            )
        ",
            )
            .map_err(sql)?;
        let rows = stmt
            .query_map(rusqlite::params![py::sql_param(&through)?], |r| {
                r.get::<_, String>(0)
            })
            .map_err(sql)?;
        let mut out = Vec::new();
        for row in rows {
            let lesson = py::item(&loads(row.map_err(sql)?.as_bytes())?, "body")?.clone();
            let keep = py::truthy(py::get(&lesson, "active", &none)?)
                && py::eq(py::item(&lesson, "project")?, py::item(&ticket, "project")?)
                && py::eq(py::item(&lesson, "profile")?, &profile)
                && (!py::truthy(py::get(&lesson, "area", &none)?)
                    || py::eq(py::item(&lesson, "area")?, py::get(&ticket, "area", &none)?));
            if keep {
                out.push(lesson);
            }
        }
        Ok(out)
    };

    // Reconstruct only the proposal. Shadow sends every eligible lesson.
    let found = plan(&work, historical, "bounded", py::item(&saved, "limit")?)?;
    let mut proof = found.summary;
    proof["mode"] = py::item(&saved, "mode")?.clone();
    proof["through"] = through.clone();
    require(py::eq(&proof, &saved), "selection_mismatch", "")?;
    let shadow = py::eq(&saved["mode"], &json!("shadow"));
    let len = found.ranked.len();
    let from = usize::try_from(start).unwrap_or(usize::MAX).min(len);
    let to = from.saturating_add(100).min(len);
    let page: Vec<Value> = found.ranked[from..to]
        .iter()
        .map(|r| {
            let proposed = found.selected.contains_key(&r.id);
            json!({"id": r.id, "revision": r.revision, "proposed": proposed,
                   "included": shadow || proposed})
        })
        .collect();
    let end = u128::from(start) + page.len() as u128;
    let next = if end < len as u128 {
        json!(end as u64)
    } else {
        Value::Null
    };
    Ok(json!({
        "project": py::item(&ticket, "project")?, "attempt": py::item(&attempt, "id")?,
        "selection": saved, "lessons": page,
        "launched": py::truthy(py::get(&attempt, "launched", &none)?), "next": next,
    }))
}

/// `confirm(c, ticket, sent, selected, used)`: confirm precisely the launch snapshot, even if the
/// catalog changed while unlocked.
pub fn confirm(
    c: &Store,
    ticket: &Value,
    sent: &[Value],
    selected: &Map<String, Value>,
    used: &Value,
) -> Result<(), Error> {
    let acknowledged: Vec<&str> = match used {
        Value::Array(items) => items.iter().filter_map(Value::as_str).collect(),
        _ => Vec::new(),
    };
    let route = py::item(ticket, "route")?;
    let zero = json!(0);
    let none = Value::Null;
    for lesson in sent {
        let key = py::item(lesson, "id")?;
        let receipt = hash(&json!([py::item(ticket, "attempt")?, key]))?;
        if c.get("guidance_receipt", &receipt)?.is_some() {
            continue;
        }
        let Value::String(instruction) = py::item(lesson, "instruction")? else {
            return Err(Error::raised("AttributeError"));
        };
        let sha = sha256_hex(instruction.as_bytes());
        let seen = acknowledged.contains(&sha.as_str());
        let size = instruction.len();
        let key_text = match key {
            Value::String(s) => s.clone(),
            _ => return Err(Error::new(FALLBACK, "lesson id that is not a string")),
        };
        let data = json!({
            "lesson": key, "lesson_revision": py::item(lesson, "rev")?,
            "project": py::item(lesson, "project")?, "ticket": py::item(ticket, "id")?,
            "attempt": py::item(ticket, "attempt")?, "instruction": sha, "bytes": size,
            "acknowledged": seen, "profile": py::item(route, "profile")?,
            "revision": py::item(route, "profile_revision")?,
            "proposed": selected.contains_key(&key_text),
        });
        c.put(
            "guidance_receipt",
            &receipt,
            data.as_object().unwrap(),
            None,
        )?;
        let current = c.need("lesson", &key_text)?;
        let count = py::add(
            py::get(&current, "acknowledged", &zero)?,
            &json!(i64::from(seen)),
        )?;
        let revision = if seen {
            py::item(route, "profile_revision")?.clone()
        } else {
            py::get(&current, "acknowledged_revision", &none)?.clone()
        };
        let deliveries = py::add(py::get(&current, "deliveries", &zero)?, &json!(1))?;
        let bytes = py::add(py::item(&current, "bytes")?, &json!(size))?;
        let updated = py::merge(
            &current,
            json!({
                "uses": count, "acknowledged": count, "acknowledged_revision": revision,
                "deliveries": deliveries, "bytes": bytes,
            }),
        );
        c.put("lesson", &key_text, updated.as_object().unwrap(), None)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn shown(got: Result<Value, Error>) -> Value {
        match got {
            Ok(v) => json!({"ok": v}),
            Err(e) => match e.exception {
                Some(name) => json!({"exception": name}),
                None => json!({"error": e.code}),
            },
        }
    }

    /// `settings` and `plan` against Python 3.14 (`tests/vectors/guidance_delivery.py`).
    #[test]
    fn settings_and_plan_match_python() {
        let vectors = include_str!("../../tests/vectors/guidance_delivery.json");
        let cases: Vec<Value> = serde_json::from_str(vectors).unwrap();
        assert!(cases.len() >= 100);
        for case in cases {
            let got = if case["fn"] == "settings" {
                settings(&case["policy"]).map(|(mode, limit)| json!([mode, limit]))
            } else {
                let lessons = case["lessons"].as_array().unwrap().clone();
                let mode = case["mode"].as_str().unwrap();
                plan(&case["work"], || Ok(lessons), mode, &case["limit"]).map(|p| {
                    let ranked: Vec<Value> = p
                        .ranked
                        .iter()
                        .map(|r| {
                            json!([
                                [-i64::from(r.exact), -(r.hits as i64), r.global, r.id],
                                r.size,
                                r.revision
                            ])
                        })
                        .collect();
                    json!({"original": p.original, "ranked": ranked, "selected": p.selected,
                           "summary": p.summary})
                })
            };
            assert_eq!(shown(got), case["expect"], "{case}");
        }
    }
}
