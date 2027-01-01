//! `engine/ticket_notice.py`: an agent notices something that does not belong to its ticket. It
//! becomes a ticket of its own.
//!
//! The agent only describes it, in its last message. Plain code opens the ticket, and the owner's
//! setting decides whether it starts. The agent's own ticket never gets wider, and a bad list never
//! harms the finished work.

use super::delivery_checks::SECRET;
use super::intake::{CREDENTIAL, KEY};
use super::response_edits::NOTICED;
use super::{ticket_start, work};
use crate::py::json::{loads_str, raw_decode};
use crate::py::{self, at, truthy};
use crate::pylib::casefold::casefold;
use crate::pylib::re::Regex;
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Map, Value, json};
use std::sync::LazyLock;

pub const SOURCE: &str = "ticket.notice";
const EACH: usize = 3;
/// `MOST`: the longest each field may be, in characters.
const MOST: [(&str, usize); 3] = [("title", 120), ("problem", 1500), ("where", 300)];

/// `ASK.format(...)` for an agent that answers with edits: the list goes into that same object.
const ASK_EDITS: &str = "If you notice a fault that does not belong to this ticket, leave it as it is and report it. Add this to the same JSON object, after \"edits\": \"noticed\": [{\"title\": \"...\", \"problem\": \"What is wrong and how you can tell\", \"where\": \"repo/path\"}]. At most 3, only what you saw yourself in the source and what would do harm if it stayed. No matters of taste, no wishes, no names of people, no credentials. Leave it out when there is nothing.";
/// `ASK.format(...)` for an agent that works on files and ends with a message.
const ASK_END: &str = "If you notice a fault that does not belong to this ticket, leave it as it is and report it. End your last message with { \"noticed\": [{\"title\": \"...\", \"problem\": \"What is wrong and how you can tell\", \"where\": \"repo/path\"}]}. At most 3, only what you saw yourself in the source and what would do harm if it stayed. No matters of taste, no wishes, no names of people, no credentials. Leave it out when there is nothing.";

/// A password may be an ordinary word. Rather an ordinary word too few in a ticket than a password
/// in it.
static PASSWORD: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(
        r#"((?:pass(?:word|wd|phrase|code)|pwd)["'`]?\s{0,3}[:=]\s{0,3}["'`]?)(?!\[left out\])[^\s"'`]{4,}"#,
    )
});
static WORD: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\w+"));

/// `_open(c, t)`: the tickets this ticket's agents noticed so far.
/// `x.get(key)`.
fn get(x: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_opt(x, key)?.cloned().unwrap_or(Value::Null))
}

fn open(c: &Store, t: &Value) -> Result<usize, Error> {
    let id = at(t, "id")?;
    let mut n = 0;
    for x in c.all("ticket")? {
        if py::eq(&get(&x, "noticed_in")?, id) {
            n += 1;
        }
    }
    Ok(n)
}

/// `offer(c, t, edits=...)`: what the agent is told. Nothing, where tickets wait for the owner
/// anyway or runs are compared with each other. An agent that answers with edits puts the list into
/// that same object. Two answers could cost it the work.
pub fn offer(c: &Store, t: &Value, edits: bool) -> Result<Map<String, Value>, Error> {
    let p = c.need_value("project", at(t, "project")?)?;
    let zero = json!(0);
    let depth = py::get_default(t, "depth", &zero)?;
    let quiet = !py::eq(at(t, "role")?, &json!("implementation"))
        || ticket_start::active(c, at(&p, "id")?)?.is_none()
        || !ticket_start::ordinary(&p, t)?
        || !py::lt(depth, &json!(6))?
        || open(c, t)? >= EACH;
    let mut out = Map::new();
    if !quiet {
        out.insert(
            "notice".into(),
            json!(if edits { ASK_EDITS } else { ASK_END }),
        );
    }
    Ok(out)
}

fn parsed(text: &str) -> Result<Value, Error> {
    loads_str(text).map_err(|_| Error::raised("ValueError"))
}

fn text_of(raw: &[u8]) -> Result<&str, Error> {
    std::str::from_utf8(raw).map_err(|_| Error::raised("ValueError"))
}

/// `read(provider, raw)`: the list at the end of the agent's last message.
pub fn read(provider: &str, raw: &[u8]) -> Result<Value, Error> {
    let raw = text_of(raw)?;
    let text = match provider {
        "codex" => {
            let mut rows = Vec::new();
            for line in crate::py::text::splitlines(raw) {
                if !py::strip(line).is_empty() {
                    rows.push(parsed(line)?);
                }
            }
            let mut found = json!("");
            for x in rows.iter().rev() {
                if py::eq(py::item(x, "type")?, &json!("item.completed"))
                    && py::eq(
                        py::item(py::item(x, "item")?, "type")?,
                        &json!("agent_message"),
                    )
                {
                    found = py::item(py::item(x, "item")?, "text")?.clone();
                    break;
                }
            }
            found
        }
        "claude" => {
            let whole = parsed(raw)?;
            let result = get(&whole, "result")?;
            if truthy(&result) { result } else { json!("") }
        }
        _ => {
            let whole = parsed(raw)?;
            return Ok(match py::get_opt(&whole, "noticed")? {
                Some(v) => v.clone(),
                None => json!([]),
            });
        }
    };
    // `json.loads(text)`: only text can be read.
    let Value::String(text) = text else {
        return Err(Error::raised("TypeError"));
    };
    match loads_str(&text) {
        Ok(Value::Object(whole)) => Ok(whole.get("noticed").cloned().unwrap_or(json!([]))),
        Ok(_) => Ok(json!([])),
        Err(_) => {
            let Some(last) = NOTICED.finditer(&text).last().map(|m| m.start()) else {
                return Ok(json!([]));
            };
            let (found, _) = raw_decode(&text[last..]).map_err(|_| Error::raised("ValueError"))?;
            Ok(py::item(&found, "noticed")?.clone())
        }
    }
}

/// `_same(title)`: a title as it reads, whatever its case and punctuation.
fn same(title: &str) -> String {
    let folded = casefold(title);
    WORD.finditer(&folded)
        .iter()
        .map(|m| m.as_str().to_string())
        .collect::<Vec<_>>()
        .join(" ")
}

/// What `take` counts as a wrong list rather than a failure: Python's `Error` and the listed
/// exceptions.
fn wrong(e: &Error, exceptions: &[&str]) -> bool {
    e.code != FALLBACK
        && match &e.exception {
            None => true,
            Some(name) => exceptions.contains(&name.as_str()),
        }
}

/// `take(c, t, provider, raw)`: open what holds up. Whatever is wrong with the list, the work
/// itself goes on.
pub fn take(c: &mut Store, t: &Value, provider: &str, raw: &[u8]) -> Result<(), Error> {
    if offer(c, t, false)?.is_empty() {
        return Ok(());
    }
    let project = at(t, "project")?.clone();
    let id = py::str(at(t, "id")?);
    let rows = match read(provider, raw) {
        Ok(Value::Array(rows)) => rows,
        Ok(_) => {
            c.event(
                "notice_ignored",
                &id,
                &json!({"project": project, "why": "invalid_notice"}),
            )?;
            return Ok(());
        }
        Err(e)
            if wrong(
                &e,
                &[
                    "ValueError",
                    "KeyError",
                    "TypeError",
                    "AttributeError",
                    "RecursionError",
                ],
            ) =>
        {
            c.event(
                "notice_ignored",
                &id,
                &json!({"project": project, "why": "invalid_notice"}),
            )?;
            return Ok(());
        }
        Err(e) => return Err(e),
    };
    let room = EACH as i64 - open(c, t)? as i64;
    for (n, row) in rows.iter().enumerate() {
        let n = n as i64;
        let tried = require(n < room, "too_many_notices", "").and_then(|_| submit(c, t, row));
        match tried {
            Ok(()) => {}
            Err(e) if wrong(&e, &["TypeError", "ValueError"]) => {
                let why = if e.exception.is_none() {
                    e.code.clone()
                } else {
                    "invalid_notice".into()
                };
                c.event(
                    "notice_ignored",
                    &id,
                    &json!({"project": project, "why": why}),
                )?;
                if n >= room {
                    return Ok(());
                }
            }
            Err(e) => return Err(e),
        }
    }
    Ok(())
}

/// `pattern.sub(replace, text)` for a pattern that never matches the empty string.
fn sub(
    pattern: &Regex,
    text: &str,
    replace: impl Fn(&crate::pylib::re::Match) -> String,
) -> String {
    let mut out = String::with_capacity(text.len());
    let mut last = 0;
    for m in pattern.finditer(text) {
        out.push_str(&text[last..m.start()]);
        out.push_str(&replace(&m));
        last = m.end();
    }
    out.push_str(&text[last..]);
    out
}

/// `hidden(text)`: a key in the source is worth a ticket. The key itself is not repeated.
pub fn hidden(text: &str) -> Result<String, Error> {
    require(!text.contains("-----BEGIN"), "notice_holds_credential", "")?;
    // Every match of SECRET is ASCII, so what is left stays UTF-8.
    let text = String::from_utf8(SECRET.sub(b"[left out]", text.as_bytes()))
        .map_err(|_| Error::raised("UnicodeDecodeError"))?;
    let text = sub(&KEY, &text, |_| "[left out]".into());
    let text = sub(&CREDENTIAL, &text, |m| match m.group(1) {
        Some(name) if !name.is_empty() => format!("{name}: [left out]"),
        _ => "[left out]".into(),
    });
    Ok(sub(&PASSWORD, &text, |m| {
        format!("{}[left out]", m.group(1).unwrap_or_default())
    }))
}

/// `_submit(c, t, row)`.
fn submit(c: &mut Store, t: &Value, row: &Value) -> Result<(), Error> {
    let ok = match row {
        Value::Object(m) => {
            m.contains_key("title")
                && m.contains_key("problem")
                && m.iter().all(|(k, v)| {
                    MOST.iter().find(|(f, _)| f == k).is_some_and(|(_, most)| {
                        v.as_str()
                            .is_some_and(|v| !py::strip(v).is_empty() && v.chars().count() <= *most)
                    })
                })
        }
        _ => false,
    };
    require(ok, "invalid_notice", "")?;
    let field = |k: &str| -> Result<String, Error> {
        let v = row.get(k).and_then(Value::as_str).unwrap_or("");
        Ok(py::strip(&hidden(v)?).to_string())
    };
    let (title, problem, place) = (field("title")?, field("problem")?, field("where")?);
    let title = py::split(&title).join(" ");
    let name = same(&title);
    require(!name.is_empty(), "invalid_notice", "")?;
    // Known already, or a person said no to it. What was done once and is back deserves another
    // ticket.
    let project = at(t, "project")?;
    let mut found = Vec::new();
    for x in c.all("ticket")? {
        if !py::eq(at(&x, "project")?, project) {
            continue;
        }
        let Value::String(other) = at(&x, "title")? else {
            return Err(Error::raised("AttributeError"));
        };
        if same(other) == name {
            found.push(x);
        }
    }
    for x in &found {
        let state = at(x, "state")?;
        let settled = ["completed", "superseded"]
            .iter()
            .any(|s| py::eq(state, &json!(s)));
        let reopened = !["cancelled", "rejected"]
            .iter()
            .any(|s| py::eq(state, &json!(s)))
            && truthy(&get(x, "external_closed")?)
            && {
                let link = ticket_start::link(c, x)?;
                let seen = match py::get_opt(&link, "seen")? {
                    Some(v) => v.clone(),
                    None => json!({}),
                };
                truthy(&get(&seen, "finished")?)
            };
        require(settled || reopened, "known_already", "")?;
    }
    // What a stranger wrote may have led the agent here. So this one waits for its own yes, as
    // theirs did.
    let ask = ticket_start::origin(c, t)? == "outside";
    let mut ids: Vec<Value> = found
        .iter()
        .map(|x| at(x, "id").cloned())
        .collect::<Result<_, _>>()?;
    // Ticket IDs are text, which always orders.
    ids.sort_by(|a, b| py::ordering(a, b).unwrap_or(std::cmp::Ordering::Equal));
    let dedup = mw_core::digest(&json!([SOURCE, project, name, ids]))
        .map_err(|_| Error::raised("ValueError"))?;
    let value: String = problem.chars().take(500).collect();
    let mut instructions = format!(
        "An agent noticed this while it worked on {}. Check first that it is so.\n\n{problem}",
        py::str(at(t, "id")?)
    );
    if !place.is_empty() {
        instructions.push_str(&format!("\n\nWhere: {place}"));
    }
    let a = json!({
        "project": project, "title": title, "value": value, "source": SOURCE,
        "priority": at(t, "priority")?, "instructions": instructions, "dedup": dedup,
    });
    let o = work::Submit {
        noticed_in: t.clone(),
        ask,
        ..Default::default()
    };
    work::submit(c, &a, &o)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Twin, root, run_python};

    /// What an agent may write, and what it is asked to leave out.
    fn texts() -> Vec<String> {
        let key = concat!("gh", "p_", "abcdefghijklmnopqrstuvwxyz0123456789"); // gitleaks:allow (made-up test input)
        let aws = concat!("AK", "IA", "ABCDEFGHIJKLMNOP"); // gitleaks:allow (made-up test input)
        let outside = format!("outside:{}", "ab".repeat(32));
        [
            "The login form drops the session cookie.",
            "password: hunter2 is in config.py",
            "PASSWORD=\"correct-horse\" and pwd : 'x1y2z3'",
            "passphrase=[left out] already",
            concat!("token = abc123", "def456 in the file"),
            &format!("a key {key} here"),
            &format!("cloud {aws} key"),
            concat!("-----BEGIN RSA PRI", "VATE KEY----- oh no"),
            &format!("someone pasted {outside} in a ticket"),
            "https://user:s3cretpass@example.test/path",
            "Bearer abcdefghijklmnop1234 sent",
            "caf\u{e9} p\u{e4}sswort: nein",
            "pwd=abc",
            "",
        ]
        .iter()
        .map(|s| s.to_string())
        .collect()
    }

    /// What the agents' clients print, and what is wrong with some of it.
    fn outputs() -> Vec<(&'static str, String)> {
        let row =
            json!({"title": "Stale cache", "problem": "It never expires", "where": "app/cache.py"});
        let list = json!({"noticed": [row]});
        let message = |text: &str| {
            let line =
                json!({"type": "item.completed", "item": {"type": "agent_message", "text": text}});
            format!("{{\"type\":\"turn.started\"}}\n{line}\n\n")
        };
        let claude = |text: Value| json!({"result": text}).to_string();
        vec![
            ("claude", claude(json!(list.to_string()))),
            (
                "claude",
                claude(json!(format!(
                    "Done. {} and more {}",
                    json!({"noticed": []}),
                    list
                ))),
            ),
            ("claude", claude(json!("Done, nothing else."))),
            ("claude", claude(json!(null))),
            ("claude", claude(json!(5))),
            ("claude", claude(json!("[1, 2]"))),
            ("claude", claude(json!("{\"noticed\": {\"a\": 1}}"))),
            ("claude", claude(json!("text {\"noticed\": [1, 2]"))),
            ("claude", "not json".into()),
            ("codex", message(&list.to_string())),
            ("codex", message("no list here")),
            ("codex", "{\"type\": \"turn.started\"}\n".into()),
            ("codex", "{oops\n".into()),
            ("external", list.to_string()),
            ("external", "{}".into()),
            ("external", "[]".into()),
            ("claude", "\u{ff}".into()),
        ]
    }

    #[test]
    fn helpers_match_python() {
        let texts = texts();
        let outputs = outputs();
        let script = "import json, sys\nsys.path.insert(0, 'engine')\nimport ticket_notice as n\nfrom core import Error\n\
             d = json.load(sys.stdin)\n\
             def show(f, *a):\n\
             \x20   try:\n\
             \x20       return {'ok': f(*a)}\n\
             \x20   except Error as e:\n\
             \x20       return {'error': e.code}\n\
             \x20   except Exception:\n\
             \x20       return {'exception': True}\n\
             print(json.dumps([show(n.hidden, t) for t in d['texts']] + [n._same(t) for t in d['texts']] \
             + [show(n.read, p, r) for p, r in d['outputs']]))\n";
        let input = json!({"texts": texts, "outputs": outputs}).to_string();
        let out = run_python(&["-c", script], input.as_bytes(), &root());
        let want: Value = serde_json::from_slice(&out).expect("json");
        let shown = |r: Result<Value, Error>| match r {
            Ok(v) => json!({"ok": v}),
            Err(e) if e.exception.is_some() => json!({"exception": true}),
            Err(e) => json!({"error": e.code}),
        };
        let mut got: Vec<Value> = texts
            .iter()
            .map(|t| shown(hidden(t).map(|s| json!(s))))
            .collect();
        got.extend(texts.iter().map(|t| json!(same(t))));
        got.extend(outputs.iter().map(|(p, r)| shown(read(p, r.as_bytes()))));
        let want = want.as_array().expect("list");
        assert_eq!(want.len(), got.len());
        for (i, (w, g)) in want.iter().zip(&got).enumerate() {
            assert_eq!(w, g, "case {i}");
        }
    }

    /// Projects, tickets and earlier work that an agent's notices meet, made by Python.
    const SEED: &str = r#"
import work
from core import digest
c = Context(home, "seed")
c.put("project", "demo", dict(branch="main", repos={}, mirrors={}, dependencies={}, gaps=[], policy=dict(intent={})))
c.put("project", "other", dict(branch="main", repos={}, mirrors={}, dependencies={}, gaps=[], policy=dict(intent={})))
c.put("ticket_start", "demo", dict(project="demo", tickets="everything", ready=[], hold=[], authors=[], routes={},
                                   limits={}))
def ticket(key, project="demo", **extra):
    t = work.submit(c, dict(id=key, project=project, title="Change " + key, scope=["docs/" + key], acceptance=["works"],
                            dedup="d-" + key, value="Why " + key, risk="routine", recovery="revert",
                            budget=dict(cash=0, seconds=600)))
    return c.put("ticket", key, dict(t, **extra))
for n in range(1, 21):
    ticket(f"T{n}")
ticket("T-deep", depth=6)
ticket("T-other", project="other")
ticket("T-review", role="review")
ticket("T-out", external="gh/7")
c.put("source", digest(["demo", "gh/7"]), dict(route="gh", ticket="T-out", seen=dict(outside=True)))
# What was noticed before: done, refused, closed as done on the tracker, and closed without that.
for key, state, extra in (("done", "completed", {}), ("refused", "cancelled", {}),
                          ("fixed", "ready", dict(external="gh/8", external_closed=True)),
                          ("dropped", "ready", dict(external="gh/9", external_closed=True))):
    t = ticket("K-" + key)
    c.put("ticket", t["id"], dict(t, title="Known " + key, state=state, **extra))
c.put("source", digest(["demo", "gh/8"]), dict(route="gh", ticket="K-fixed", seen=dict(finished=True)))
c.put("source", digest(["demo", "gh/9"]), dict(route="gh", ticket="K-dropped", seen={}))
c.unlock()
c.close()
"#;

    /// One list for each ticket: the parent, the client and what it printed.
    fn takes() -> Vec<(&'static str, &'static str, String)> {
        let row = |title: &str, problem: &str| json!({"title": title, "problem": problem});
        let list =
            |rows: Value| json!({"result": json!({"noticed": rows}).to_string()}).to_string();
        let good = row("Stale  cache\tentries", "The cache never expires entries.");
        vec![
            ("T1", "claude", list(json!([good]))),
            ("T2", "claude", list(json!([good, row("Other bug", "Another")]))),
            ("T3", "claude", list(json!([row("a", "b"), row("b", "c"), row("c", "d"), row("d", "e"), row("e", "f")]))),
            ("T4", "claude", list(json!([row("Key leak", concat!("password: hunter2 and token = abc123", "def456 here"))]))),
            ("T5", "claude", list(json!([row("Leak", "-----BEGIN KEY in config")]))),
            ("T6", "claude", list(json!([row("Known done", "back again"), row("Known refused", "again"),
                                         row("KNOWN fixed!", "again"), row("known dropped", "again")]))),
            ("T7", "claude", list(json!([{"title": "x"}, {"title": "x", "problem": "y", "extra": 1},
                                         {"title": "   ", "problem": "y"}, {"title": "!!!", "problem": "y"},
                                         {"title": 5, "problem": "y"}, "row"]))),
            ("T8", "claude", list(json!({"a": 1}))),
            ("T9", "claude", "broken".into()),
            ("T10", "claude", list(json!([row(&"t".repeat(121), "p"), row("Long", &"p".repeat(1501)),
                                          {"title": "Where", "problem": "p", "where": "w".repeat(301)}]))),
            ("T11", "external", json!({"noticed": [good, {"title": "Placed", "problem": "p", "where": "lib/x.py"}]}).to_string()),
            ("T-deep", "claude", list(json!([good]))),
            ("T-other", "claude", list(json!([good]))),
            ("T-review", "claude", list(json!([good]))),
            ("T-out", "claude", list(json!([row("From outside", "A stranger led here")]))),
            ("T1", "claude", list(json!([row("Second", "p"), row("Third", "p"), row("Fourth", "p")]))),
        ]
    }

    /// The tickets opened and the notices ignored, without their IDs and clocks.
    const REPORT: &str = r#"
import json
rows = [json.loads(r[0]) for r in c.db.execute("select data from records where kind='ticket' order by id")]
opened = sorted([[t["noticed_in"], t["title"], t["value"], t["source"], t["instructions"], t["dedup"], t.get("depth"),
                  t.get("own_approval"), t["priority"], t["state"]] for t in rows if t.get("noticed_in")])
ignored = [[r[0], json.loads(r[1])] for r in c.db.execute("select id, data from events where kind='notice_ignored' order by seq")]
print(json.dumps(dict(opened=opened, ignored=ignored)))
"#;

    #[test]
    fn take_matches_python() {
        let (python, rust) = (Twin::new(), Twin::new());
        python.python(SEED);
        rust.python(SEED);
        let takes = takes();
        let mut code =
            String::from("import json, ticket_notice\nc = Context(home, 'twin-request')\n");
        for (key, provider, raw) in &takes {
            code.push_str(&format!(
                "ticket_notice.take(c, c.need('ticket', {key:?}), {provider:?}, json.loads({:?}))\n",
                json!(raw).to_string()
            ));
        }
        code.push_str("c.commit()\n");
        code.push_str(REPORT);
        let want = python.python(&code).pop().expect("report");
        let mut c = rust.store();
        for (key, provider, raw) in &takes {
            let t = c.need("ticket", key).expect("ticket");
            take(&mut c, &t, provider, raw.as_bytes()).expect("take");
        }
        c.commit().expect("commit");
        drop(c);
        let got = rust
            .python(&format!("c = Context(home, 'read')\n{REPORT}"))
            .pop()
            .expect("report");
        assert_eq!(want["ignored"], got["ignored"]);
        assert_eq!(want["opened"], got["opened"]);
        // Each outcome the cases aim at happened.
        let opened = want["opened"].to_string();
        for part in [
            "Stale cache entries",
            "password: [left out]",
            "Known done",
            "KNOWN fixed!",
            "Where: lib/x.py",
        ] {
            assert!(opened.contains(part), "{part} in {opened}");
        }
        let ignored = want["ignored"].to_string();
        for code in [
            "too_many_notices",
            "notice_holds_credential",
            "known_already",
            "invalid_notice",
        ] {
            assert!(ignored.contains(code), "{code} in {ignored}");
        }
    }
}
