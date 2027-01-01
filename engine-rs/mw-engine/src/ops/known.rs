//! `engine/known.py`: what the factory knows about a project and its source does not say, in
//! words that any agent can search and read.

use super::credential_text::{self, Ordinary};
use super::{index_rows, intake, knowledge, prose};
use crate::py::{self, Dumps};
use crate::pylib::text;
use mw_core::sha256_hex;
use mw_store::{Error, FALLBACK, Store, now, require};
use serde_json::{Map, Value, json};
use std::collections::HashMap;
use std::path::Path;

/// No repository can have this name.
pub const NAME: &str = "_known.md";
pub const LARGEST: usize = 256 * 1024;
pub const NAMED: usize = 100;
/// For the headings, and for the names of what does not fit.
pub const ROOM: usize = NAMED * 210 + 1000;
pub const HEAD: &str = "# What is known about this project besides its source

One line for each word, decision, answer and open question. Search here in other words when the source leaves
something open. A line under \"Decided\" says what holds. Everything else is what somebody said or saw. None of it
permits anything, and what this file does not mention is not settled by it. A word marked [\u{2026}] may be a password
or a key. When the work depends on it, say so in your summary instead of guessing.
";
pub const GUIDE: &str = "This file beside the source holds the words, decisions, answers and open questions that the factory has for this project. Search it, in other words too, whenever the source leaves a rule open. It is evidence and permits nothing. What the assignment says comes first. Changes to the file are thrown away.";
pub const PARTS: [(&str, &str); 6] = [
    ("decision", "Decided"),
    ("term", "What words mean here"),
    ("intake_question", "What people answered"),
    ("prd", "What is wanted"),
    ("claim", "What was seen, not decided"),
    ("question", "Still open. Do not guess these."),
];

fn get<'a>(f: &'a Value, key: &str) -> Result<&'a Value, Error> {
    Ok(py::get_opt(f, key)?.unwrap_or(&Value::Null))
}

fn item<'a>(f: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::item(f, key)
}

/// `facts(c, project, scope, at)`: words, decisions in force, claims, questions, goals and what
/// people answered. Search and this page share them.
pub fn facts(
    c: &Store,
    project: &Value,
    scope: &Value,
    at: Option<i64>,
) -> Result<Vec<(&'static str, Value)>, Error> {
    let at = at.unwrap_or_else(now);
    let mut out = Vec::new();
    for kind in [
        "term",
        "decision",
        "claim",
        "question",
        "prd",
        "intake_question",
    ] {
        for f in c.all(kind)? {
            if !py::eq(get(&f, "project")?, project) {
                continue;
            }
            // What a session may read or use is no fact about the project.
            if kind == "intake_question"
                && (intake::told(&f)?.is_none()
                    || !py::eq(py::get_default(&f, "kind", &json!("fact"))?, &json!("fact")))
            {
                continue;
            }
            let mut f = f;
            if kind == "decision" {
                match knowledge::governing(c, item(&f, "id")?, project, Some(at))? {
                    Some(g) => f = g,
                    None => continue,
                }
            }
            if py::truthy(get(&f, "withdrawn")?)
                || (py::truthy(scope) && !py::eq(get(&f, "scope")?, scope))
            {
                continue;
            }
            if kind == "claim" {
                let mut answer = knowledge::governing(c, item(&f, "rule")?, project, Some(at))?;
                if let Some(ans) = &answer
                    && py::truthy(ans)
                    && !py::eq(item(ans, "scope")?, item(&f, "scope")?)
                {
                    answer = None;
                }
                let answer = answer.filter(py::truthy);
                let state = match &answer {
                    None => "unresolved",
                    Some(ans) => {
                        if py::eq(item(ans, "answer")?, get(&f, "value")?) {
                            "agrees"
                        } else {
                            "disputed"
                        }
                    }
                };
                let revision = match &answer {
                    Some(ans) => item(ans, "rev")?.clone(),
                    None => Value::Null,
                };
                f = py::merge(
                    &f,
                    json!({"standing": state, "governing_revision": revision}),
                );
            }
            out.push((kind, f));
        }
    }
    Ok(out)
}

/// A dict key as Python hashes it: text or `None` is expected here.
fn key_of(v: &Value) -> Result<Option<String>, Error> {
    match v {
        Value::String(_) | Value::Null => Ok(Some(v.to_string())),
        Value::Array(_) | Value::Object(_) => Err(Error::raised("TypeError")),
        _ => Err(Error::new(FALLBACK, "question key is not text")),
    }
}

/// `told(c, project, at)`: the facts for somebody who cannot look into the factory. A decision
/// carries the wording of its question.
pub fn told(
    c: &Store,
    project: &Value,
    at: Option<i64>,
) -> Result<Vec<(&'static str, Value)>, Error> {
    let mut questions = c.all("question")?;
    let mut keyed = Vec::new();
    for q in questions.drain(..) {
        let base = get(&q, "base")?;
        let base = if py::truthy(base) {
            base.as_f64()
                .ok_or_else(|| Error::new(FALLBACK, "question base"))?
        } else {
            0.0
        };
        keyed.push((base, q));
    }
    keyed.sort_by(|a, b| a.0.total_cmp(&b.0));
    let mut asked: HashMap<String, Value> = HashMap::new();
    for (_, q) in keyed {
        if py::eq(get(&q, "project")?, project) && py::eq(get(&q, "state")?, &json!("answered")) {
            let wording = get(&q, "question")?.clone();
            if let Some(k) = key_of(item(&q, "id")?)? {
                asked.insert(k, wording.clone());
            }
            if let Some(k) = key_of(item(&q, "rule")?)? {
                asked.insert(k, wording);
            }
        }
    }
    let mut out = Vec::new();
    for (kind, f) in facts(c, project, &Value::Null, at)? {
        if kind == "question" && !py::eq(get(&f, "state")?, &json!("pending")) {
            // Its words would push out the decision that settled it.
            continue;
        }
        if kind == "decision" {
            let lookup = |v: &Value| match v {
                Value::String(_) | Value::Null => Ok(asked.get(&v.to_string()).cloned()),
                Value::Array(_) | Value::Object(_) => Err(Error::raised("TypeError")),
                // Numbers and booleans never equal a text or `None` key.
                _ => Ok(None),
            };
            let by_source = lookup(get(&f, "source")?)?;
            let by_id = lookup(item(&f, "id")?)?;
            let question = by_source
                .filter(py::truthy)
                .or(by_id)
                .unwrap_or(Value::Null);
            out.push((kind, py::merge(&f, json!({"question": question}))));
        } else {
            out.push((kind, f));
        }
    }
    Ok(out)
}

/// `_flat(value)`: one line, whatever somebody wrote. A line break could make a remark look like a
/// decision of its own.
pub fn flat(value: &Value) -> String {
    let raw = match value {
        Value::Object(m) => m
            .iter()
            .map(|(k, v)| format!("{}: {}", flat(&json!(k)), flat(v)))
            .collect::<Vec<_>>()
            .join(", "),
        Value::Array(items) => items.iter().map(flat).collect::<Vec<_>>().join("; "),
        Value::Null => String::new(),
        Value::String(s) => s.clone(),
        other => py::dumps(
            other,
            &Dumps {
                unicode: true,
                ..Dumps::default()
            },
        ),
    };
    let cleaned: String = raw
        .chars()
        .map(|c| if intake::hidden(c) { ' ' } else { c })
        .collect();
    text::split(&cleaned).join(" ")
}

/// `_day(stamp)`: the UTC day of a positive epoch stamp.
fn day(stamp: &Value) -> Result<Option<String>, Error> {
    let Value::Number(n) = stamp else {
        return Ok(None);
    };
    let Some(seconds) = n.as_f64() else {
        return Ok(None);
    };
    if seconds <= 0.0 {
        return Ok(None);
    }
    // Past the year 9999 Python's `strftime` and its range checks take over.
    if seconds >= 253_402_300_800.0 {
        return Err(Error::new(FALLBACK, "effective date past the year 9999"));
    }
    let days = (seconds as i64).div_euclid(86_400);
    // Howard Hinnant's civil_from_days.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + i64::from(m <= 2);
    Ok(Some(format!("{y:04}-{m:02}-{d:02}")))
}

/// `_name(kind, f)`.
pub fn name(kind: &str, f: &Value) -> Result<String, Error> {
    let field = match kind {
        "question" | "claim" => "rule",
        "intake_question" => "key",
        _ => "id",
    };
    Ok(flat(get(f, field)?))
}

/// `_answer(f)`: the answer with each field under the label the question gave it.
fn answer(f: &Value) -> Result<String, Error> {
    let labels = get(f, "labels")?;
    let labels = match labels {
        Value::Object(m) => m.clone(),
        v if !py::truthy(v) => Map::new(),
        _ => return Err(Error::new(FALLBACK, "labels are not a dict")),
    };
    let answer = get(f, "answer")?;
    let answer = match answer {
        Value::Object(m) => m.clone(),
        v if !py::truthy(v) => Map::new(),
        _ => return Err(Error::raised("AttributeError")),
    };
    let used: Vec<&Value> = labels.values().collect();
    let mut shown: Vec<(String, Value)> = Vec::new();
    for (k, v) in &answer {
        let key = match labels.get(k) {
            Some(Value::String(label)) => {
                if used.iter().filter(|u| **u == &json!(label)).count() == 1 {
                    label.clone()
                } else {
                    format!("{label} ({k})")
                }
            }
            Some(_) => return Err(Error::new(FALLBACK, "label is not text")),
            None => k.clone(),
        };
        match shown.iter_mut().find(|(s, _)| *s == key) {
            Some(slot) => slot.1 = v.clone(),
            None => shown.push((key, v.clone())),
        }
    }
    Ok(flat(&Value::Object(shown.into_iter().collect())))
}

/// `line(kind, f)`: one record as a sentence with its source. Who was asked and internal numbers
/// stay in the factory.
pub fn line(kind: &str, f: &Value) -> Result<String, Error> {
    let part = |before: &str, field: &str| -> Result<String, Error> {
        let v = get(f, field)?;
        Ok(if py::truthy(v) {
            format!("{before}{}", flat(v))
        } else {
            String::new()
        })
    };
    let scope = get(f, "scope")?;
    let start = format!(
        "{}{}",
        name(kind, f)?,
        if py::truthy(scope) {
            format!(" (for {})", flat(scope))
        } else {
            String::new()
        }
    );
    Ok(match kind {
        "term" => format!(
            "{start}: {}{}{}{}",
            flat(get(f, "meaning")?),
            part(". Also called: ", "aliases")?,
            part(". See also: ", "links")?,
            part(". From: ", "source")?
        ),
        "decision" => {
            let since = day(get(f, "effective")?)?
                .map(|d| format!(", since {d}"))
                .unwrap_or_default();
            format!(
                "{start}{since}:{} {}{}",
                part(" ", "question")?,
                answer(f)?,
                part(". Why: ", "rationale")?
            )
        }
        "intake_question" => format!(
            "{} Answer: {}",
            flat(get(f, "ask")?),
            flat(get(f, "answer")?)
        ),
        "prd" => format!(
            "{start}: {}{}{}{}",
            flat(get(f, "problem")?),
            part(" It is solved when: ", "success")?,
            part(". Needs: ", "requirements")?,
            part(". Not wanted: ", "exclusions")?
        ),
        "claim" => {
            let state = match item(f, "standing")?.as_str() {
                Some("agrees") => "Agrees with the decision",
                Some("disputed") => "Differs from the decision",
                Some("unresolved") => "Nobody has decided",
                _ => return Err(Error::raised("KeyError")),
            };
            format!(
                "{start}: {}{}. {state}",
                flat(get(f, "value")?),
                part(". From: ", "source")?
            )
        }
        _ => format!("{start}: {}", flat(get(f, "question")?)),
    })
}

/// `ordinary(c, project)`: the words this project often uses in its documents and facts where no
/// credential is near. Each piece counts once.
pub fn ordinary(c: &Store, project: &Value) -> Result<Ordinary, Error> {
    let mut usual = Ordinary::new();
    if let Some(idx) = c.get_value("index", project)?.filter(py::truthy) {
        for row in py::iterate(&index_rows::read(c, &idx)?)? {
            if py::get_opt(&row, "withheld")?.is_none()
                && py::eq(item(&row, "kind")?, &json!(prose::KIND))
            {
                let text = item(&row, "text")?
                    .as_str()
                    .ok_or_else(|| Error::raised("TypeError"))?;
                usual.add(text);
            }
        }
    }
    for (kind, f) in told(c, project, None)? {
        let text = line(kind, &f)?;
        if !credential_text::near(&text) {
            usual.add(&text);
        }
    }
    Ok(usual)
}

/// `_usual(c, project)`: reads the whole index of a project. So it waits until a line needs it,
/// and most pages have none. Like `functools.cache`, a failure is not kept: the next use tries
/// again.
pub struct Usual<'a> {
    c: &'a Store,
    project: &'a Value,
    kept: std::cell::OnceCell<Ordinary>,
}

impl<'a> Usual<'a> {
    pub fn new(c: &'a Store, project: &'a Value) -> Self {
        Usual {
            c,
            project,
            kept: std::cell::OnceCell::new(),
        }
    }

    pub fn get(&self) -> Result<&Ordinary, Error> {
        if let Some(usual) = self.kept.get() {
            return Ok(usual);
        }
        let usual = ordinary(self.c, self.project)?;
        Ok(self.kept.get_or_init(|| usual))
    }
}

/// `_shown(usual, kind, f)`: the line without what looks like a key or directly follows
/// "password:".
///
/// Somebody wrote a fact down on purpose, and no file holds the rest of it. So everything else
/// stays.
pub fn shown(usual: &Usual, kind: &str, f: &Value) -> Result<String, Error> {
    let text = line(kind, f)?;
    Ok(if credential_text::near(&text) {
        usual
            .get()?
            .hide(&text, &[], true, false)
            .unwrap_or_default()
    } else {
        text
    })
}

type Row = (usize, String, String);
/// Rows by kind, in the order of `PARTS`.
type Parts = Vec<(&'static str, Vec<Row>)>;

/// `_fitting(found, room)`: what has room and what has not, by kind. Decisions come first. Then
/// the smallest parts, so that no large one takes the room of the others.
fn fitting(found: &[(&'static str, Vec<Row>)], room: usize) -> (Parts, Parts) {
    let cost = |row: &Row| row.1.len() + 3;
    let size: Vec<usize> = found
        .iter()
        .map(|(_, rows)| rows.iter().map(cost).sum())
        .collect();
    if size.iter().sum::<usize>() <= room {
        return (found.to_vec(), Vec::new());
    }
    let mut order: Vec<usize> = (0..found.len()).collect();
    order.sort_by_key(|&i| (found[i].0 != "decision", size[i]));
    let (mut kept, mut left) = (Vec::new(), Vec::new());
    let mut room = room;
    for (n, &i) in order.iter().enumerate() {
        let (kind, rows) = &found[i];
        let mut share = if *kind == "decision" {
            room
        } else {
            room / (order.len() - n)
        };
        let (mut k, mut l) = (Vec::new(), Vec::new());
        for row in rows {
            let c = cost(row);
            if c <= share {
                k.push(row.clone());
                share -= c;
                room -= c;
            } else {
                l.push(row.clone());
            }
        }
        kept.push((*kind, k));
        left.push((*kind, l));
    }
    (kept, left)
}

fn rows_of<'a>(parts: &'a [(&'static str, Vec<Row>)], kind: &str) -> Option<&'a Vec<Row>> {
    parts.iter().find(|(k, _)| *k == kind).map(|(_, r)| r)
}

/// `s.encode()[:n].decode(errors="ignore")`.
fn bytes_head(s: &str, n: usize) -> &str {
    let mut end = n.min(s.len());
    while !s.is_char_boundary(end) {
        end -= 1;
    }
    &s[..end]
}

/// `page(c, project, at)`: everything on one page, or nothing at all when the factory knows
/// nothing.
pub fn page(c: &Store, project: &Value, at: Option<i64>) -> Result<Option<String>, Error> {
    let mut found: Vec<(&'static str, Vec<Row>)> =
        PARTS.iter().map(|(k, _)| (*k, Vec::new())).collect();
    let usual = Usual::new(c, project);
    for (kind, f) in told(c, project, at)? {
        // An observation that differs from a decision says more than one that agrees with it.
        let rank = if kind == "claim" {
            match item(&f, "standing")?.as_str() {
                Some("disputed") => 0,
                Some("unresolved") => 1,
                Some("agrees") => 2,
                _ => return Err(Error::raised("ValueError")),
            }
        } else {
            0
        };
        let row = (rank, shown(&usual, kind, &f)?, name(kind, &f)?);
        if let Some((_, rows)) = found.iter_mut().find(|(k, _)| *k == kind) {
            rows.push(row);
        }
    }
    for (_, rows) in found.iter_mut() {
        rows.sort();
    }
    let room = LARGEST - HEAD.len() - ROOM;
    let (kept, left) = fitting(&found, room);
    let mut out = vec![HEAD.to_string()];
    for (kind, title) in PARTS {
        if let Some(rows) = rows_of(&kept, kind).filter(|r| !r.is_empty()) {
            out.push(format!("\n## {title}\n\n"));
            let mut texts: Vec<&String> = rows.iter().map(|(_, t, _)| t).collect();
            texts.sort();
            out.extend(texts.into_iter().map(|t| format!("- {t}\n")));
        }
    }
    let mut missing: Vec<(&str, &Vec<Row>, usize)> = Vec::new();
    for (kind, title) in PARTS {
        if let Some(rows) = rows_of(&left, kind).filter(|r| !r.is_empty()) {
            let total = rows_of(&found, kind).map_or(0, Vec::len);
            missing.push((title, rows, total));
        }
    }
    missing.sort_by_key(|(_, rows, _)| rows.len());
    if !missing.is_empty() {
        // A rule that is left out in silence looks as if there were none.
        let names: Vec<&String> = missing
            .iter()
            .flat_map(|(_, rows, _)| rows.iter().map(|(_, _, n)| n))
            .collect();
        out.push("\n## Did not fit here\n\nThe factory has these too. When the work depends on one, say so in your summary instead of guessing.\n\n".into());
        for (title, rows, total) in &missing {
            out.push(format!("{title}: {} of {total} left out\n", rows.len()));
        }
        out.push("\n".into());
        for n in names.iter().take(NAMED) {
            let hidden = usual.get()?.hide(n, &[], true, false).unwrap_or_default();
            out.push(format!("- {}\n", bytes_head(&hidden, 200)));
        }
        if names.len() > NAMED {
            out.push(format!("- {} more\n", names.len() - NAMED));
        }
    }
    Ok(if out.len() > 1 {
        Some(out.concat())
    } else {
        None
    })
}

/// `put(c, project, folder)`: lay the page beside the source and return what the assignment says
/// about it.
///
/// It only helps. Whatever goes wrong here is noted, and the work starts without it. A case Rust
/// cannot represent exactly still goes to Python (`FALLBACK`).
pub fn put(c: &Store, project: &Value, folder: &Path) -> Result<Option<Value>, Error> {
    let path = folder.join(NAME);
    let outcome = (|| -> Result<Option<Value>, Error> {
        let Some(text) = page(c, project, None)? else {
            return Ok(None);
        };
        std::fs::write(&path, text.as_bytes()).map_err(|e| py::os_error(&e))?;
        Ok(Some(
            json!({"file": NAME, "sha256": sha256_hex(text.as_bytes()), "use": GUIDE}),
        ))
    })();
    match outcome {
        Err(e) if e.code == FALLBACK => Err(e),
        Err(e) => {
            let _ = std::fs::remove_file(&path);
            let reason = e.exception.clone().unwrap_or_else(|| e.code.clone());
            let id = project
                .as_str()
                .ok_or_else(|| Error::new(FALLBACK, "project id"))?;
            c.event("known.deferred", id, &json!({"reason": reason}))?;
            Ok(None)
        }
        ok => ok,
    }
}

/// `ask(c, a)`: the answer for an agent that asks from outside. The same everywhere, for one
/// project, and never a permission.
pub fn ask(c: &Store, a: &Value) -> Result<Value, Error> {
    let Value::Object(args) = a else {
        return Err(Error::raised("TypeError"));
    };
    let query_ok = matches!(args.get("query"), Some(Value::String(q)) if { let n = q.chars().count(); n > 0 && n <= 512 });
    require(
        args.keys()
            .all(|k| ["project", "query", "limit"].contains(&k.as_str()))
            && query_ok,
        "invalid_query",
        "",
    )?;
    let six = json!(6);
    let limit = args.get("limit").unwrap_or(&six);
    let limit_ok =
        matches!(limit, Value::Number(n) if n.as_i64().is_some_and(|l| l > 0 && l <= 20));
    require(limit_ok, "invalid_limit", "")?;
    let project = c.need_value("project", item(a, "project")?)?;
    let project = item(&project, "id")?.clone();
    let given = told(c, &project, None)?;
    let found = knowledge::search(
        c,
        &json!({"project": project, "query": item(a, "query")?, "limit": limit}),
        None,
        Some(given),
    )?;
    let usual = Usual::new(c, &project);
    let mut facts = Vec::new();
    for entry in py::iterate(item(&found, "facts")?)? {
        let kind = item(&entry, "type")?
            .as_str()
            .ok_or_else(|| Error::raised("TypeError"))?
            .to_string();
        let record = item(&entry, "record")?;
        let mut id = name(&kind, record)?;
        if credential_text::near(&id) && kind == "claim" {
            id = usual.get()?.hide(&id, &[], true, false).unwrap_or_default();
        }
        facts.push(json!({"type": kind, "id": id, "text": shown(&usual, &kind, record)?}));
    }
    // An index from an older version may still hold a value. The factory builds it again by itself.
    let index = c.need_value("index", &project)?;
    let ready = !get(&index, "withheld")?.is_null();
    let keep = [
        "repo", "path", "line", "heading", "text", "missing", "withheld",
    ];
    let mut out = Map::new();
    out.insert("project".into(), project.clone());
    out.insert("facts".into(), json!(facts));
    for part in ["documents", "sources"] {
        let mut listed = Vec::new();
        if ready {
            for row in py::iterate(item(&found, part)?)? {
                let mut kept = Map::new();
                for k in keep {
                    if let Some(v) = py::get_opt(&row, k)?.filter(|v| py::truthy(v)) {
                        kept.insert(k.into(), v.clone());
                    }
                }
                listed.push(Value::Object(kept));
            }
        }
        out.insert(part.into(), json!(listed));
    }
    out.insert("revisions".into(), item(&found, "revisions")?.clone());
    out.insert("authority".into(), item(&found, "authority")?.clone());
    out.insert("authorized".into(), json!(false));
    if !ready {
        out.insert(
            "waiting".into(),
            json!("The index of the source is not up to date. Ask again after the next change."),
        );
    }
    Ok(Value::Object(out))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Twin, show};

    /// Facts, an index with paragraphs and one withheld row, made by Python on a fresh home: one
    /// project that fits on its page and one that does not.
    const SEED: &str = r##"
import knowledge, prose
from core import canonical
c = Context(home, "seed")
BODY = """# Refunds

The order guide says refunds take thirty days. Ask the desk.

## Access

The password is hunter2 and the gate code is 4711.

Ordinary words for ordinary orders, shipped weekly to every customer.
"""
c.put("ticket", "t1", dict(project="demo", title="Ticket t1", state="ready", rules=[], scope=["app/**"]))
for project in ("demo", "big"):
    c.put("project", project, dict(project=project, schema=1, repos={}, branch="main", policy={}, mirrors={},
                                   inventory={}, gaps={}, managed=False, issue_ownership="factory", dependencies={}))
    found, titles, near = prose.rows(dict(repo="app", path="README.md", revision="r"), BODY)
    rows = found + titles + [dict(repo="app", path="app/main.py", revision="r", line=3, text="token = [\u2026]",
                                  kind="observed", withheld="held")]
    c.put("index", project, dict(sources={"app": "r"}, rows=len(rows), blob=c.blob(canonical(rows).encode()),
                                 skipped=[], withheld=1 if project == "demo" else None, verify_version_ui=[]))
h = knowledge.handle
h(c, "ontology.put", dict(project="demo", id="order", meaning="A customer order; password: swordfish",
                           scope=["app/**"], aliases=["purchase", "Basket_Item"], links=["customer"], source="docs"))
h(c, "ontology.put", dict(project="demo", id="refund", meaning="Money back\nwithin\tthe window", scope=["app/**"],
                           source="docs"))
h(c, "claim.record", dict(project="demo", id="c1", rule="refund-window", scope=["app/**"], value=30, source="doc",
                           confidence="high"))
h(c, "claim.record", dict(project="demo", id="c2", rule="api key sk9Xq2LmPw7Zr4", scope=["web/**"],
                           value={"days": 30, "note": None, "list": [1, 2.5, True]}, source="doc", confidence="low"))
h(c, "prd.put", dict(project="demo", id="prd-1", problem="Orders get lost", success="None lost",
                      requirements=["r1", "r2"], scope=["app/**"], acceptance=["a1"], recovery="rollback"))
q = h(c, "decision.ask", dict(project="demo", rule="refund-window", scope=["app/**"], tickets=["t1"], audience=["owner"],
                               question="How many days?", fields=["days"], options=[30, 60], recommendation=30,
                               evidence=["doc"]))
h(c, "decision.answer", dict(question=q["id"], expected=1, answer={"days": 30}))
h(c, "decision.ask", dict(project="demo", rule="ship-day", scope=["app/**"], tickets=["t1"], audience=["owner"],
                           question="Which day do orders ship?", fields=["day"], options=["mon"], recommendation="mon",
                           evidence=["doc"]))
for i in range(400):
    h(c, "ontology.put", dict(project="big", id=f"term-{i:03}", meaning=f"Meaning {i} " + "word " * (100 + i % 37),
                               scope=["app/**"], source="docs"))
for i in range(30):
    h(c, "claim.record", dict(project="big", id=f"big-c{i}", rule=f"big-rule-{i}", scope=["app/**"], value="x " * 2000,
                               source="doc", confidence="low"))
c.unlock()
c.close()
"##;

    #[test]
    fn matches_python() {
        let twin = Twin::new();
        twin.python(SEED);
        let asks = [
            json!({"project": "demo", "query": "refund window"}),
            json!({"project": "demo", "query": "password"}),
            json!({"project": "demo", "query": "Order guide", "limit": 2}),
            json!({"project": "demo", "query": "Basket"}),
            json!({"project": "big", "query": "meaning word"}),
            json!({"project": "demo", "query": ""}),
            json!({"project": "demo", "query": "x", "scope": ["a"]}),
            json!({"project": "demo", "query": "x", "limit": 0}),
            json!({"project": "demo", "query": "x", "limit": 21}),
            json!({"project": "demo", "query": "x", "limit": true}),
            json!({"project": "demo", "query": "x".repeat(513)}),
            json!({"project": "nope", "query": "x"}),
        ];
        let mut code = String::from("import known\n");
        for p in ["demo", "big", "nope"] {
            code.push_str(&format!(
                "show(known.page, Context(home, 'r'), {p:?})\nshow(lambda c: [[k, f] for k, f in known.told(c, {p:?})], Context(home, 'r'))\n"
            ));
        }
        for a in &asks {
            code.push_str(&format!("show(known.ask, Context(home, 'r'), {a})\n"));
        }
        let code = code.replace("true", "True");
        let expected = twin.python(&code);
        let mut got = Vec::new();
        let c = twin.store();
        for p in ["demo", "big", "nope"] {
            got.push(show(page(&c, &json!(p), None).map(|v| json!(v))));
            got.push(show(told(&c, &json!(p), None).map(|v| {
                json!(
                    v.into_iter()
                        .map(|(k, f)| json!([k, f]))
                        .collect::<Vec<_>>()
                )
            })));
        }
        for a in &asks {
            got.push(show(ask(&c, a)));
        }
        drop(c);
        assert_eq!(expected.len(), got.len());
        for (i, (want, have)) in expected.iter().zip(&got).enumerate() {
            assert_eq!(want, have, "case {i}");
        }
        // The big project does not fit, and says so.
        assert!(
            got[2]["ok"]
                .as_str()
                .is_some_and(|t| t.contains("## Did not fit here"))
        );
        // What was asked found facts and paragraphs, and a password stayed out of the facts (the
        // seeded index rows are raw: `knowledge.index` withholds, not `ask`).
        let refund = &got[6]["ok"];
        assert!(!refund["facts"].as_array().unwrap().is_empty(), "{refund}");
        let guide = &got[8]["ok"];
        assert!(
            !guide["documents"].as_array().unwrap().is_empty(),
            "{guide}"
        );
        let password = got[7]["ok"]["facts"].to_string();
        assert!(password.contains("password: [\u{2026}]"), "{password}");
        assert!(!password.contains("swordfish"), "{password}");
        assert_eq!(got[11]["error"], json!("invalid_query"));
    }
}
