//! `engine/guardrail_corrections.py`: what a person said about an answer, kept apart from what
//! agents find. Helper-only: `guardrail_answers` and `guardrails` call it.
//!
//! An agent examines the project. A person only corrects it: "we use something else for that, you
//! missed it". A later look that finds nothing is not evidence against them, so it never replaces
//! what they said. New evidence that disagrees is shown beside it, and the person decides.
//!
//! Records are Python dicts here: `get` is `dict.get` (a missing key reads as `None`) and `at` is
//! `d[k]` (a missing key raises KeyError).

use super::guardrail_answers::{self as answers, KIND};
use super::guardrail_questions as questions;
use crate::py;
use crate::pylib::re::Regex;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, now, require, stored};
use serde_json::{Map, Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::LazyLock;

pub const DAYS: i64 = 180 * 86400;
const TERMS: usize = 10;
const HEARD: usize = 60;
const IDENTITY: [&str; 9] = [
    "kind", "repo", "path", "mark", "id", "ref", "caught", "from", "note",
];
const WORDS: [&str; 3] = ["state", "note", "at"];
/// Only the person can say which is right, or whether what they said still holds.
pub const ASK: [&str; 3] = ["disagreement", "expired", "new_risk"];

static NAME: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[a-z0-9][a-z0-9 .+-]{1,39}"));

static NULL: Value = Value::Null;

/// `d.get(k)` on a stored dict.
fn get<'a>(d: &'a Value, k: &str) -> &'a Value {
    d.get(k).unwrap_or(&NULL)
}

fn has(d: &Value, k: &str) -> bool {
    d.get(k).is_some()
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn text(v: &Value) -> Result<String, Error> {
    v.as_str()
        .map(str::to_string)
        .ok_or_else(|| Error::new(FALLBACK, "a name that is not text"))
}

/// `d.get(k, ())` iterated: only a missing key is an empty tuple.
fn seq_of(d: &Value, k: &str) -> Result<Vec<Value>, Error> {
    match d.get(k) {
        None => Ok(Vec::new()),
        Some(v) => py::iterate(v),
    }
}

/// `set(d.get(k, ()))` of text, for names and digests.
fn texts_of(d: &Value, k: &str) -> Result<BTreeSet<String>, Error> {
    seq_of(d, k)?.iter().map(text).collect()
}

/// `sorted(s)[-HEARD:]`.
fn last(s: &BTreeSet<String>, n: usize) -> Value {
    let all: Vec<&String> = s.iter().collect();
    json!(all[all.len().saturating_sub(n)..])
}

fn object(v: Value) -> Result<Map<String, Value>, Error> {
    match v {
        Value::Object(m) => Ok(m),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `dict(d, **changes)`.
fn with(d: &Value, changes: &[(&str, Value)]) -> Result<Value, Error> {
    let mut m = object(d.clone())?;
    for (k, v) in changes {
        m.insert((*k).to_string(), v.clone());
    }
    Ok(Value::Object(m))
}

/// `identity(item)`: what stays the same when the same evidence is cited again. Another date is
/// not another finding.
pub fn identity(item: &Value) -> Result<String, Error> {
    hash(&Value::Array(
        IDENTITY.iter().map(|k| get(item, k).clone()).collect(),
    ))
}

fn statements(record: &Value) -> Result<Vec<Value>, Error> {
    let mut out = Vec::new();
    for i in py::iterate(py::at(record, "evidence")?)? {
        if is(py::at(&i, "kind")?, "statement") && is(py::at(&i, "from")?, "client") {
            out.push(i);
        }
    }
    Ok(out)
}

/// `_heard(record)`: the client's words that already gave this question an answer. Words behind
/// an open question have yet to.
fn heard(record: Option<&Value>) -> Result<BTreeSet<String>, Error> {
    let Some(record) = record.filter(|r| py::truthy(r)) else {
        return Ok(BTreeSet::new());
    };
    let mut out = texts_of(record, "heard")?;
    if !is(py::at(record, "state")?, "unknown") {
        for i in statements(record)? {
            out.insert(identity(&i)?);
        }
    }
    Ok(out)
}

/// `_which(said)`: tell one answer from another. Every new answer has other words, another state
/// or another time.
fn which(said: &Value) -> Result<Value, Error> {
    if !py::truthy(said) {
        return Ok(said.clone());
    }
    Ok(json!(hash(&Value::Array(
        WORDS.iter().map(|k| get(said, k).clone()).collect()
    ))?))
}

/// `_spoken(record, heard, last)`: what a person says in this answer: their own words when they
/// answer directly, or else the latest statement.
fn spoken(record: &Value, heard: &BTreeSet<String>, last: &Value) -> Result<Value, Error> {
    let state = py::at(record, "state")?;
    if is(state, "unknown") {
        return Ok(Value::Null);
    }
    if is(py::at(record, "respondent_kind")?, "human") {
        let at = match record.get("updated") {
            Some(v) => v.clone(),
            None => json!(now()),
        };
        let until = py::add(&at, &json!(DAYS))?;
        return Ok(json!({
            "state": state, "note": py::at(record, "why")?, "at": at, "until": until,
        }));
    }
    // The same words under another date are not another answer, unless they still say the same thing.
    let mut said: Option<Value> = None;
    for i in statements(record)? {
        let fresh = !heard.contains(&identity(&i)?)
            || py::truthy(last)
                && py::eq(py::at(last, "state")?, state)
                && py::eq(get(last, "note"), py::at(&i, "note")?);
        if !fresh {
            continue;
        }
        // `max(found, key=at)`: the first of equals.
        let later = match &said {
            None => true,
            Some(s) => py::lt(py::at(s, "at")?, py::at(&i, "at")?)?,
        };
        if later {
            said = Some(i);
        }
    }
    Ok(match said {
        None => Value::Null,
        Some(s) => json!({
            "note": py::at(&s, "note")?, "at": py::at(&s, "at")?, "until": py::at(&s, "until")?,
            "state": state,
        }),
    })
}

/// `_held(record)`: the person's last word on this question, including that they took it back.
fn held(record: Option<&Value>) -> Result<Value, Error> {
    let Some(record) = record.filter(|r| py::truthy(r)) else {
        return Ok(Value::Null);
    };
    if has(record, "said") {
        return Ok(get(record, "said").clone());
    }
    // Recorded by a version that kept no separate answer.
    let said = spoken(record, &BTreeSet::new(), &Value::Null)?;
    if !py::truthy(&said) {
        return Ok(said);
    }
    with(
        &said,
        &[
            ("risks", py::at(record, "risks")?.clone()),
            ("known", known(record)?),
        ],
    )
}

/// `sorted(map(identity, record["evidence"]))`.
fn known(record: &Value) -> Result<Value, Error> {
    let mut ids = Vec::new();
    for i in py::iterate(py::at(record, "evidence")?)? {
        ids.push(identity(&i)?);
    }
    ids.sort();
    Ok(json!(ids))
}

/// `_own(record)`: which answer this whole record is, when a person gave it rather than an agent.
fn own(record: Option<&Value>) -> Result<Value, Error> {
    match record.filter(|r| py::truthy(r)) {
        Some(r) if !has(r, "said") => which(&held(Some(r))?),
        Some(r) => Ok(get(r, "own").clone()),
        None => Ok(Value::Null),
    }
}

/// `word(record)`: the answer a person gave to this question and has not taken back.
pub fn word(record: Option<&Value>) -> Result<Value, Error> {
    let said = held(record)?;
    if py::truthy(&said) && !is(py::at(&said, "state")?, "unknown") {
        Ok(said)
    } else {
        Ok(Value::Null)
    }
}

/// `latest(record, replaced)`: what a person last said about a need, and the other answer when
/// they answered both questions.
pub fn latest(record: Option<&Value>, replaced: Option<&Value>) -> Result<(Value, Value), Error> {
    let mut found: Vec<Value> = [word(replaced)?, word(record)?]
        .into_iter()
        .filter(py::truthy)
        .collect();
    if found.len() == 2 && py::lt(py::at(&found[1], "at")?, py::at(&found[0], "at")?)? {
        found.swap(0, 1);
    }
    let other = if found.len() == 2 && !py::eq(&which(&found[0])?, &which(&found[1])?) {
        found[0].clone()
    } else {
        Value::Null
    };
    Ok((found.last().cloned().unwrap_or(Value::Null), other))
}

/// `cited(*records)`: every check ever cited for a question. Leaving one out of a later answer
/// does not excuse what it missed.
pub fn cited(records: &[Option<&Value>]) -> Result<BTreeSet<String>, Error> {
    let mut out = BTreeSet::new();
    for r in records.iter().flatten().filter(|r| py::truthy(r)) {
        out.extend(texts_of(r, "checks")?);
    }
    for r in records.iter().flatten().filter(|r| py::truthy(r)) {
        for i in py::iterate(py::at(r, "evidence")?)? {
            if is(py::at(&i, "kind")?, "check") {
                out.insert(text(py::at(&i, "id")?)?);
            }
        }
    }
    Ok(out)
}

fn sorted_cited(records: &[Option<&Value>]) -> Result<Value, Error> {
    Ok(json!(cited(records)?.into_iter().collect::<Vec<_>>()))
}

/// `carry(prior, data, replaced)`: keep a person's answer when somebody looks again. Only a newer
/// answer from a person takes its place. Returns the record, and the new answer if a person gave
/// one.
pub fn carry(
    prior: Option<&Value>,
    data: &Value,
    replaced: Option<&Value>,
) -> Result<(Value, Value), Error> {
    // `max((_held(replaced), _held(prior)), key=at)`: the first of equals.
    let mut last = Value::Null;
    for said in [held(replaced)?, held(prior)?] {
        if !py::truthy(&said) {
            continue;
        }
        if !py::truthy(&last) || py::lt(py::at(&last, "at")?, py::at(&said, "at")?)? {
            last = said;
        }
    }
    let mut ears = heard(prior)?;
    ears.extend(heard(replaced)?);
    let mut words = spoken(data, &ears, &last)?;
    let before = latest(prior, replaced)?.0;
    // Citing something the client said before their last answer does not make it their latest.
    if py::truthy(&words)
        && !is(py::at(data, "respondent_kind")?, "human")
        && py::truthy(&last)
        && py::le(py::at(&words, "at")?, py::at(&last, "at")?)?
    {
        words = Value::Null;
    }
    let mut ears = heard(prior)?;
    ears.extend(heard(Some(data))?);
    let mut data = with(
        data,
        &[
            ("recalled", json!(true)),
            ("checks", sorted_cited(&[prior, Some(data)])?),
            ("heard", last_of(&ears)),
        ],
    )?;
    if py::truthy(&words) {
        let was = if py::truthy(&before) {
            get(&before, "was").clone()
        } else {
            prior
                .map(|p| get(p, "state").clone())
                .unwrap_or(Value::Null)
        };
        let mut changes = vec![
            ("risks", py::at(&data, "risks")?.clone()),
            ("known", known(&data)?),
        ];
        if !(was.is_null() || is(&was, "unknown")) {
            changes.push(("was", was));
        }
        words = with(&words, &changes)?;
        let said = kept(prior, &words)?;
        let mine = which(&words)?;
        data = with(&data, &[("said", said), ("own", mine)])?;
    } else {
        data = with(&data, &[("said", held(prior)?)])?;
    }
    let seen = which(&latest(Some(&data), replaced)?.0)?;
    // Without a scan at the time, an answer covers the risks the first look after it found, not later ones.
    let same = [prior, replaced].into_iter().flatten().find(|r| {
        py::truthy(r) && py::truthy(&seen) && py::eq(get(r, "seen"), &seen) && has(r, "seen_risks")
    });
    let risks = match same {
        Some(r) => py::at(r, "seen_risks")?.clone(),
        None => py::at(&data, "risks")?.clone(),
    };
    Ok((
        with(&data, &[("seen", seen), ("seen_risks", risks)])?,
        words,
    ))
}

fn last_of(s: &BTreeSet<String>) -> Value {
    last(s, HEARD)
}

/// The CTE every `recall` query starts from. A damaged event is for the audit to report.
const HISTORY: &str = "with history as (select seq, case when json_valid(data) then json_extract(data, '$.body') end as body \
     from events where kind='guardrail_answer' and id=? and seq>?) ";

/// `recall(c, record)`: put back what a person said when a version that does not look in the
/// history has written over it.
///
/// 1.40.46 and older leave out what they do not know, and 1.40.48 takes such an answer to mean
/// that nobody spoke. Neither writes `recalled`, so any answer without it is held against its
/// history once, in the order it was written. What a person said directly counts from then on,
/// also when they took an answer back. A statement that an agent cites counts only when it is
/// newer than that.
pub fn recall(c: &Store, record: Option<Value>) -> Result<Option<Value>, Error> {
    let Some(record) = record else {
        return Ok(None);
    };
    if !py::truthy(&record) || py::truthy(get(&record, "recalled")) {
        return Ok(Some(record));
    }
    let id = text(py::at(&record, "id")?)?;
    let scalar = |sql: &str, after: i64| -> Result<Option<i64>, Error> {
        c.db()
            .query_row(
                &format!("{HISTORY}{sql}"),
                rusqlite::params![id, after],
                |r| r.get::<_, Option<i64>>(0),
            )
            .map_err(py::sql_error)
    };
    let start = scalar(
        "select max(seq) from history where json_extract(body, '$.deleted')",
        0,
    )?
    .unwrap_or(0);
    // Everything up to the last answer that was held against its history is in that answer already.
    let first = scalar(
        "select coalesce(max(case when json_extract(body, '$.recalled') then seq end), min(seq)) \
         from history where json_extract(body, '$.recalled') or json_extract(body, '$.said.at') is not null",
        start,
    )?;
    let mut bodies: Vec<Value> = Vec::new();
    if let Some(first) = first.filter(|f| *f != 0) {
        // Python reads `json_extract(data, '$.body')`. The whole event is canonical JSON, so read
        // it exactly and take its body; the same rows qualify.
        let sql = "with history as (select seq, data, case when json_valid(data) then json_extract(data, '$.body') end \
                   as body from events where kind='guardrail_answer' and id=? and seq>?) \
                   select data from history where body is not null order by seq";
        let mut stmt = c.db().prepare(sql).map_err(py::sql_error)?;
        let rows = stmt
            .query_map(rusqlite::params![id, first - 1], |r| r.get::<_, String>(0))
            .map_err(py::sql_error)?;
        for row in rows {
            let event = stored(&row.map_err(py::sql_error)?)?;
            bodies.push(py::at(&event, "body")?.clone());
        }
    }
    let project = py::at(&record, "project")?.clone();
    let mut others: Vec<(Value, Option<Value>)> = Vec::new();
    let mut kept_so_far: Option<Value> = None;
    let mut before: Option<Value> = None;
    for later in bodies {
        let Value::Object(_) = later else {
            return Err(Error::raised("AttributeError"));
        };
        let name = get(&later, "replaces").clone();
        if !others.iter().any(|(n, _)| py::eq(n, &name)) {
            py::hashable(&name)?;
            let other = if py::truthy(&name) {
                stored_answer(c, &project, &name)?
            } else {
                None
            };
            others.push((name.clone(), other));
        }
        let other = others
            .iter()
            .find(|(n, _)| py::eq(n, &name))
            .and_then(|(_, o)| o.clone());
        let said = held(other.as_ref())?;
        // What was said about the other question after this answer had no part in it.
        let replaced =
            if py::truthy(&said) && py::le(py::at(&said, "at")?, py::at(&later, "updated")?)? {
                other
            } else {
                None
            };
        kept_so_far = Some(match (&kept_so_far, &before) {
            (Some(h), Some(b)) if py::truthy(h) => taken_in(h, b, &later, replaced.as_ref())?,
            _ => later.clone(),
        });
        before = Some(later);
    }
    if let (Some(h), Some(b)) = (&kept_so_far, &before)
        && py::truthy(h)
        && !py::eq(py::at(b, "rev")?, py::at(&record, "rev")?)
    {
        // The event of the current answer is the damaged one.
        kept_so_far = Some(taken_in(h, b, &record, None)?);
    }
    let base = match kept_so_far {
        Some(h) if py::truthy(&h) => h,
        _ => record,
    };
    Ok(Some(with(&base, &[("recalled", json!(true))])?))
}

/// `answers.stored(c, dict(id=project), name)`.
pub fn stored_answer(c: &Store, project: &Value, name: &Value) -> Result<Option<Value>, Error> {
    recall(c, c.get(KIND, &answers::key(project, name)?)?)
}

/// `_taken_in(held, before, later, replaced)`: add the next answer in the history to what is
/// known so far. `before` is the one written just before it.
fn taken_in(
    kept_so_far: &Value,
    before: &Value,
    later: &Value,
    replaced: Option<&Value>,
) -> Result<Value, Error> {
    let said = get(later, "said").clone();
    let last = held(Some(kept_so_far))?;
    let mut quoted: Vec<(Value, Value)> = Vec::new();
    for i in statements(before)?.into_iter().chain(statements(later)?) {
        let note = py::at(&i, "note")?.clone();
        let at = py::at(&i, "at")?.clone();
        py::hashable(&note)?;
        py::hashable(&at)?;
        quoted.push((note, at));
    }
    let mut told = py::truthy(&said) && !py::eq(&which(&said)?, &which(get(before, "said"))?) && {
        let pair = (get(&said, "note").clone(), py::at(&said, "at")?.clone());
        !quoted
            .iter()
            .any(|(n, a)| py::eq(n, &pair.0) && py::eq(a, &pair.1))
    };
    // A word recorded at its own time was said then, whatever the clock showed before.
    told = told
        && (!py::truthy(&last) || {
            let floor = py::add(py::at(later, "updated")?, &json!(-1))?;
            let low = if py::lt(&floor, py::at(&last, "at")?)? {
                floor
            } else {
                py::at(&last, "at")?.clone()
            };
            py::le(&low, py::at(&said, "at")?)?
        });
    // Its author either knew the person's last word or wrote down a new one.
    if told || py::truthy(&said) && py::eq(&which(&said)?, &which(&last)?) {
        let mut ears = heard(Some(kept_so_far))?;
        ears.extend(heard(Some(later))?);
        return with(
            later,
            &[
                ("said", kept(Some(kept_so_far), &said)?),
                ("checks", sorted_cited(&[Some(kept_so_far), Some(later)])?),
                ("heard", last_of(&ears)),
            ],
        );
    }
    let mut replaced = replaced;
    if py::truthy(&said)
        && replaced.is_some_and(py::truthy)
        && py::eq(&which(&said)?, &which(&held(replaced)?)?)
    {
        // The other question has these words from this answer. They are not older than themselves.
        replaced = None;
    }
    let taken = carry(Some(kept_so_far), later, replaced)?.0;
    if matches!(
        py::at(later, "state")?.as_str(),
        Some("covered" | "partial")
    ) {
        return Ok(taken);
    }
    // Nobody told this author what the person said. Finding nothing is no look at the correction.
    let mut m = object(taken)?;
    m.shift_remove("seen");
    m.shift_remove("seen_risks");
    for k in ["seen", "seen_risks"] {
        if let Some(v) = kept_so_far.get(k) {
            m.insert(k.to_string(), v.clone());
        }
    }
    Ok(Value::Object(m))
}

/// `_kept(record, said)`: names and exclusions outlive the answer they came with, until it is
/// taken back. Each call says whether its own names may be shared. Listing a private name earlier
/// never shares it.
pub fn kept(record: Option<&Value>, said: &Value) -> Result<Value, Error> {
    if is(py::at(said, "state")?, "unknown") {
        return Ok(said.clone());
    }
    let old = word(record)?;
    let empty = json!({});
    let old = if py::truthy(&old) { &old } else { &empty };
    let mut given: Vec<Value> = Vec::new();
    for k in ["private", "shared"] {
        for n in seq_of(said, k)? {
            py::hashable(&n)?;
            given.push(n);
        }
    }
    let mut changes: Vec<(&str, Value)> = Vec::new();
    for k in ["private", "shared"] {
        let mut list = seq_of(said, k)?;
        for n in seq_of(old, k)? {
            py::hashable(&n)?;
            if !given.iter().any(|g| py::eq(g, &n)) {
                list.push(n);
            }
        }
        list.truncate(TERMS);
        changes.push((k, json!(list)));
    }
    let mut unrelated = texts_of(old, "unrelated")?;
    unrelated.extend(texts_of(said, "unrelated")?);
    changes.push((
        "unrelated",
        json!(unrelated.into_iter().collect::<Vec<_>>()),
    ));
    with(said, &changes)
}

/// `pass_on(c, record, change)`: a question standing in for another speaks for both, so an answer
/// already given to the other must not go stale.
pub fn pass_on(
    c: &Store,
    record: Option<&Value>,
    change: &dyn Fn(&Value) -> Result<Value, Error>,
) -> Result<(), Error> {
    if py::truthy(&word(record)?)
        && let Some(record) = record
    {
        let id = text(py::at(record, "id")?)?;
        c.put(KIND, &id, &object(change(record)?)?, None)?;
    }
    Ok(())
}

/// A change `pass_on` applies to a record.
type Change = dyn Fn(&Value) -> Result<Value, Error>;

/// What `weigh` decides: the state, a status, the answer and whether an agent has looked since.
pub struct Weighed {
    pub state: Value,
    pub standing: Option<&'static str>,
    pub said: Value,
    pub checked: bool,
}

/// `weigh(record, replaced, items, state, factory, missed, exposed)`: set the person's answer
/// against what the evidence supports now.
pub fn weigh(
    record: &Value,
    replaced: Option<&Value>,
    items: &[Value],
    state: &Value,
    factory: bool,
    missed: &[String],
    exposed: &dyn Fn(&Value) -> Result<bool, Error>,
) -> Result<Weighed, Error> {
    let (said, before) = latest(Some(record), replaced)?;
    let out = |state: &Value, standing, public: &Map<String, Value>, checked| Weighed {
        state: state.clone(),
        standing: Some(standing),
        said: Value::Object(public.clone()),
        checked,
    };
    if !py::truthy(&said) {
        return Ok(Weighed {
            state: state.clone(),
            standing: None,
            said: Value::Null,
            checked: true,
        });
    }
    let own = py::eq(&which(&said)?, &own(Some(record))?);
    let mut told = py::at(&said, "state")?.clone();
    let checked = own || py::eq(&which(&said)?, get(record, "seen"));
    let mut public = Map::new();
    for k in WORDS.iter().chain(["until", "was"].iter()) {
        if let Some(v) = said.get(*k) {
            public.insert((*k).to_string(), v.clone());
        }
    }
    if py::truthy(&before) {
        let mut b = Map::new();
        for k in WORDS {
            b.insert(k.to_string(), py::at(&before, k)?.clone());
        }
        public.insert("before".into(), Value::Object(b));
    }
    // A person can overrule what an agent concluded, never what the factory does or has seen fail.
    // A check is ruled out for one question at a time. An answer given to both is recorded on both.
    let mine = texts_of(&word(Some(record))?, "unrelated")?;
    let others = {
        let w = word(replaced)?;
        if py::truthy(&w) {
            texts_of(&w, "unrelated")?
        } else {
            mine.clone()
        }
    };
    let mut failed: BTreeSet<String> = cited(&[Some(record)])?.difference(&mine).cloned().collect();
    failed.extend(cited(&[replaced])?.difference(&others).cloned());
    failed.retain(|f| missed.contains(f));
    if is(&told, "covered") && !failed.is_empty() {
        told = json!("partial");
        public.insert("limited_by".into(), json!(failed));
    } else if is(&told, "missing") && factory {
        told = json!("partial");
    }
    let said_state = py::at(&said, "state")?;
    let limited = !py::eq(&told, said_state);
    if py::eq(&told, state) || own && limited && py::eq(state, said_state) {
        return Ok(out(
            &told,
            if limited { "limited" } else { "agrees" },
            &public,
            checked,
        ));
    }
    if own {
        // They answered from this evidence themselves. When it is gone, somebody has to look again.
        return Ok(out(state, "unsupported", &public, checked));
    }
    if py::le(py::at(&said, "until")?, &json!(now()))? {
        return Ok(out(state, "expired", &public, checked));
    }
    let risks = if py::at(&said, "risks")?.is_null() && checked {
        get(record, "seen_risks").clone()
    } else {
        py::at(&said, "risks")?.clone()
    };
    if is(&told, "not_needed") && !risks.is_null() && exposed(&risks)? {
        return Ok(out(state, "new_risk", &public, checked));
    }
    let mut fresh = false;
    for (row, raw) in items.iter().zip(py::iterate(py::at(record, "evidence")?)?) {
        if !is(py::at(row, "status")?, "holds") {
            continue;
        }
        let id = json!(identity(&raw)?);
        if py::within(py::at(&said, "known")?, &id)? {
            continue;
        }
        if is(py::at(&raw, "kind")?, "statement")
            && py::le(py::at(&raw, "at")?, py::at(&said, "at")?)?
        {
            continue;
        }
        fresh = true;
        break;
    }
    let recorded = py::at(record, "state")?;
    if checked && fresh && !is(recorded, "unknown") && !py::eq(recorded, said_state) {
        return Ok(out(&json!("unknown"), "disagreement", &public, checked));
    }
    let standing = if limited {
        "limited"
    } else if checked {
        "unconfirmed"
    } else {
        "unchecked"
    };
    Ok(out(&told, standing, &public, checked))
}

/// `steps(standing, checked, todo)`: add what a person's answer calls for, without hiding work
/// that is already waiting on somebody.
pub fn steps<'a>(standing: Option<&str>, checked: bool, todo: Vec<&'a str>) -> Vec<&'a str> {
    let waiting = todo
        .iter()
        .copied()
        .filter(|s| matches!(*s, "approve" | "wait"));
    if standing.is_some_and(|s| ASK.contains(&s)) {
        let mut out = vec!["ask"];
        out.extend(todo.iter().copied().filter(|s| *s == "recheck"));
        out.extend(waiting);
        return out;
    }
    if checked {
        return todo;
    }
    let mut out = vec!["look"];
    out.extend(waiting);
    out
}

/// `starting(name, record)`: whether this answer is about the starting question of that name.
///
/// A project may have asked something of its own under a name that a later version gave to a
/// starting question. That stays the project's question. What somebody said about it is no answer
/// to the other one.
pub fn starting(name: &str, record: Option<&Value>) -> bool {
    let Some(q) = questions::question(name) else {
        return false;
    };
    match record.filter(|r| py::truthy(r)) {
        None => true,
        Some(r) => {
            py::truthy(get(r, "starting"))
                || !py::truthy(get(r, "replaces"))
                    && (get(r, "ask").is_null() || is(get(r, "ask"), q.ask))
        }
    }
}

/// `subject(name, record)`: the question an answer speaks to: the one it replaces, or its own.
pub fn subject(name: &str, record: Option<&Value>) -> Result<String, Error> {
    let replaces = record.map(|r| get(r, "replaces")).unwrap_or(&NULL);
    if py::truthy(replaces) {
        return text(replaces);
    }
    Ok(
        if questions::question(name).is_none() || starting(name, record) {
            name.to_string()
        } else {
            format!("own {name}")
        },
    )
}

/// `terms(rows, project)`: names to look for, by question. Another project's names appear only
/// when marked as fit to share.
pub fn terms(rows: &[Value], project: &Value) -> Result<BTreeMap<String, Vec<String>>, Error> {
    let mut found: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    for row in rows {
        let said = word(Some(row))?;
        let mut names = texts_of(&said, "shared")?;
        if py::eq(py::at(row, "project")?, project) {
            names.extend(texts_of(&said, "private")?);
        }
        if !names.is_empty() {
            let question = text(py::at(row, "question")?)?;
            found
                .entry(subject(&question, Some(row))?)
                .or_default()
                .extend(names);
        }
    }
    Ok(found
        .into_iter()
        .map(|(q, n)| (q, n.into_iter().collect()))
        .collect())
}

/// `people(areas)`: how often people agreed with an agent's answer or had to correct it.
/// Unreviewed answers prove nothing.
pub fn people(areas: &Value) -> Result<Value, Error> {
    let (mut confirmed, mut corrected, mut told, mut unreviewed) = (0, 0, 0, 0);
    let Value::Object(areas) = areas else {
        return Err(Error::raised("AttributeError"));
    };
    for area in areas.values() {
        for q in py::iterate(py::at(area, "questions")?)? {
            let said = get(&q, "said");
            if py::truthy(said) {
                let was = get(said, "was");
                if was.is_null() {
                    told += 1;
                } else if py::eq(was, py::at(said, "state")?) {
                    confirmed += 1;
                } else {
                    corrected += 1;
                }
            } else if !is(q.get("recorded").unwrap_or(&json!("unknown")), "unknown") {
                unreviewed += 1;
            }
        }
    }
    Ok(json!({
        "confirmed": confirmed, "corrected": corrected, "told": told, "unreviewed": unreviewed,
    }))
}

const CORRECT_KEYS: [&str; 9] = [
    "project",
    "question",
    "state",
    "said",
    "until",
    "look_for",
    "shared",
    "unrelated",
    "expected",
];

/// `correct(c, p, a, risks)`: record what a person said. It needs no evidence, because they are
/// the source. Without a current scan the risks are unknown, so the next look records them.
pub fn correct(
    c: &Store,
    p: &Value,
    a: &Value,
    risks: Option<&BTreeSet<String>>,
) -> Result<Value, Error> {
    let Value::Object(args) = a else {
        return Err(Error::raised("TypeError"));
    };
    require(
        ["question", "state", "said"]
            .iter()
            .all(|k| args.contains_key(*k))
            && args.keys().all(|k| CORRECT_KEYS.contains(&k.as_str())),
        "invalid_correction",
        "",
    )?;
    let name = &args["question"];
    let zero = json!(0);
    let expected = args.get("expected").unwrap_or(&zero);
    let shared = args.get("shared").unwrap_or(&Value::Bool(false));
    require(
        name.is_string()
            && answers::is_int(expected)
            && answers::STATES.iter().any(|s| is(&args["state"], s))
            && shared.is_boolean(),
        "invalid_correction",
        "",
    )?;
    let project = py::at(p, "id")?;
    let prior = stored_answer(c, project, name)?;
    let name_text = name.as_str().unwrap_or_default();
    require(
        prior.as_ref().is_some_and(py::truthy) || questions::question(name_text).is_some(),
        "invalid_question",
        "",
    )?;
    require(
        !answers::replacing(c, p, name, None)?,
        "question_replaced",
        "",
    )?;
    let replaced = match &prior {
        Some(r) if py::truthy(r) && py::truthy(get(r, "replaces")) => {
            stored_answer(c, project, get(r, "replaces"))?
        }
        _ => None,
    };
    let none = json!([]);
    let names = args.get("look_for").unwrap_or(&none).clone();
    let until = match args.get("until") {
        Some(v) => v.clone(),
        None => json!(now() + DAYS),
    };
    let unrelated = args.get("unrelated").unwrap_or(&none).clone();
    let names_ok = match &names {
        Value::Array(list) => {
            list.len() <= 5
                && list
                    .iter()
                    .all(|n| n.as_str().is_some_and(|s| NAME.fullmatch(s).is_some()))
        }
        _ => false,
    };
    require(
        names_ok,
        "invalid_correction",
        "look_for takes up to five short lower-case names.",
    )?;
    let unrelated_ok = match &unrelated {
        Value::Array(list) if list.is_empty() => true,
        Value::Array(list) => {
            let cites = cited(&[prior.as_ref(), replaced.as_ref()])?;
            list.iter()
                .all(|i| i.as_str().is_some_and(|s| cites.contains(s)))
        }
        _ => false,
    };
    require(
        unrelated_ok,
        "invalid_correction",
        "unrelated names checks that were cited for this question.",
    )?;
    let t = now();
    require(
        answers::is_int(&until)
            && py::lt(&json!(t), &until)?
            && py::le(&until, &json!(t + answers::YEAR))?,
        "invalid_evidence_dates",
        "",
    )?;
    let note = answers::text_value(&args["said"], 600, "invalid_correction")?.to_string();
    let before = latest(prior.as_ref(), replaced.as_ref())?.0;
    let change: Box<Change>;
    let record: Value;
    if is(&args["state"], "unknown") {
        require(py::truthy(&before), "nothing_to_withdraw", "")?;
        change = Box::new(withdrawn);
        record = prior.clone().unwrap_or(Value::Null);
    } else {
        record = match &prior {
            Some(r) if py::truthy(r) => r.clone(),
            _ => {
                let mut sorted: Vec<String> = risks
                    .map(|r| r.iter().cloned().collect())
                    .unwrap_or_default();
                sorted.sort();
                json!({
                    "project": project, "area": name_text.split('.').next().unwrap_or_default(),
                    "question": name, "state": "unknown", "why": "No agent has looked yet",
                    "ask": questions::question(name_text).map(|q| q.ask).ok_or_else(|| Error::raised("KeyError"))?,
                    "starting": true,
                    "importance": "medium", "evidence": [], "pins": answers::pins(p)?,
                    "respondent_kind": "unknown", "recalled": true, "risks": sorted, "signals": [],
                })
            }
        };
        let was = if py::truthy(&before) {
            get(&before, "was").clone()
        } else {
            py::at(&record, "state")?.clone()
        };
        let mut ids = Vec::new();
        let other = replaced
            .as_ref()
            .filter(|r| py::truthy(r))
            .unwrap_or(&record);
        for i in py::iterate(py::at(&record, "evidence")?)?
            .into_iter()
            .chain(py::iterate(py::at(other, "evidence")?)?)
        {
            ids.push(identity(&i)?);
        }
        ids.sort();
        let mut said = json!({
            "state": args["state"], "note": note, "at": t, "until": until,
            "risks": match risks {
                None => Value::Null,
                Some(r) => json!(r.iter().collect::<Vec<_>>()),
            },
            "known": ids,
        });
        if !(was.is_null() || is(&was, "unknown")) {
            said["was"] = was;
        }
        let chosen = if shared.as_bool() == Some(true) {
            "shared"
        } else {
            "private"
        };
        said[chosen] = names;
        said["unrelated"] = unrelated;
        change = Box::new(move |record: &Value| {
            with(
                record,
                &[
                    ("own", own(Some(record))?),
                    ("checks", sorted_cited(&[Some(record)])?),
                    ("said", kept(Some(record), &said)?),
                ],
            )
        });
    }
    let id = answers::key(project, name)?;
    let expected = expected
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "revision beyond 64 bits"))?;
    let saved = c.put(KIND, &id, &object(change(&record)?)?, Some(expected))?;
    pass_on(c, replaced.as_ref(), &*change)?;
    Ok(saved)
}

/// `_withdrawn(record)`: take an answer back. What a person answered directly has nothing else
/// behind it.
fn withdrawn(record: &Value) -> Result<Value, Error> {
    let mut left = with(
        record,
        &[
            ("said", json!({"state": "unknown", "at": now()})),
            ("checks", sorted_cited(&[Some(record)])?),
            ("heard", last_of(&heard(Some(record))?)),
        ],
    )?;
    if py::truthy(&own(Some(record))?) {
        left = with(
            &left,
            &[
                ("state", json!("unknown")),
                ("why", json!("A person took this answer back")),
                ("evidence", json!([])),
                ("respondent_kind", json!("unknown")),
            ],
        )?;
        if let Value::Object(m) = &mut left {
            m.shift_remove("options");
        }
    }
    with(&left, &[("own", Value::Null)])
}
