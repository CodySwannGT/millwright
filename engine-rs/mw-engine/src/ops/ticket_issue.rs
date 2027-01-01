//! `engine/ticket_issue.py`: put the factory's own tickets on the team's issue list, where people
//! look.
//!
//! An agent notices a fault, an alert comes in, or an agent outside asks for something. Such a
//! ticket is only in the factory, so nobody sees it when it needs a person, and nobody can say
//! "not now". Once the owner allows it, each gets one issue. The issue carries a mark, and the
//! next read of the list connects the two by it. Then it is a ticket like any other.

use super::{signals, ticket_notice, ticket_start, ticket_voice, trackers};
use crate::py::json::loads_str;
use crate::py::{self, Dumps, at, truthy};
use crate::pylib::casefold::casefold;
use crate::pylib::re::Regex;
use crate::pylib::text::is_word;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, now, require};
use serde_json::{Map, Value, json};
use std::sync::LazyLock;

pub const KIND: &str = "ticket_issue";
/// As in outside.py, which needs this module's neighbours.
pub const OUTSIDE: &str = "outside";
pub const UNSEEN: i64 = 900;
pub const LONGEST: usize = 4300;
/// These do not say who can read a list. GitHub does.
const NAMES: [(&str, &str); 2] = [("linear", "Linear"), ("jira", "Jira")];
/// The tracker said no, so nothing was written.
static REFUSED: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"http_4(?!01|08|09|25|29)\d\d"));
static MARK: LazyLock<Regex> = LazyLock::new(|| Regex::new("mw-([a-f0-9]{64})"));
static MARKS: LazyLock<Regex> = LazyLock::new(|| Regex::new("mw-[a-f0-9]{64}"));

/// `CLOSED`.
pub fn closed() -> Value {
    json!({"state": "closed", "state_reason": "completed"})
}

fn get<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    Ok(py::get_opt(v, key)?.unwrap_or(&Value::Null))
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// `NAMES[provider]`, or None when the provider is none of them. Only hashable keys reach a dict.
fn name(provider: &Value) -> Result<Option<&'static str>, Error> {
    py::hashable(provider)?;
    Ok(NAMES.iter().find(|(k, _)| provider == *k).map(|(_, v)| *v))
}

/// `own(t)`: opened by the factory itself or through it. A part of another ticket stays with that
/// one.
pub fn own(t: &Value) -> Result<bool, Error> {
    if !py::eq(at(t, "role")?, &json!("implementation")) || truthy(get(t, "parent")?) {
        return Ok(false);
    }
    for k in ticket_start::OWN_APPROVAL {
        if truthy(get(t, k)?) {
            return Ok(false);
        }
    }
    let source = at(t, "source")?;
    Ok(ticket_start::FACTORY
        .iter()
        .chain([OUTSIDE].iter())
        .any(|s| py::eq(source, &json!(s)))
        || truthy(get(t, "episode")?))
}

/// `missing(t, rule)`: a ticket of the factory's own that has no issue yet, and may get one.
pub fn missing(t: &Value, rule: &Value) -> Result<bool, Error> {
    let tell = at(rule, "tell")?;
    if !truthy(py::get_opt(tell, "open")?.unwrap_or(&Value::Null))
        || !own(t)?
        || truthy(get(t, "external")?)
    {
        return Ok(false);
    }
    let state = at(t, "state")?;
    Ok(!ticket_start::LANDED
        .iter()
        .chain(["superseded"].iter())
        .any(|s| py::eq(state, &json!(s))))
}

/// `writable(c, p)`: the project's lists that the factory may read and write, the trusted ones
/// when there are such.
pub fn writable(c: &Store, p: &Value) -> Result<Vec<Value>, Error> {
    let mut lists = trackers::of(p)?;
    if lists.is_empty() {
        let mut ids = Vec::new();
        for r in c.all("route")? {
            if py::eq(at(&r, "project")?, at(p, "id")?) {
                ids.push(at(&r, "id")?.clone());
            }
        }
        ticket_start::sort(&mut ids)?;
        lists = ids;
    }
    let mut found = Vec::new();
    for key in lists {
        let r = c.get_value("route", &key)?.unwrap_or_else(|| json!({}));
        if truthy(get(&r, "enabled")?) {
            let actions = py::iterate(at(&r, "actions")?)?;
            for a in &actions {
                py::hashable(a)?;
            }
            if ["sync", "issue"]
                .iter()
                .all(|w| actions.iter().any(|a| a == *w))
            {
                found.push(r);
            }
        }
    }
    Ok(found)
}

/// `_named(tell)`: the lists of which the owner said that not everybody can read them.
fn named(tell: &Value) -> Result<Vec<Value>, Error> {
    let open = if truthy(tell) {
        py::get_opt(tell, "open")?
    } else {
        None
    };
    match open {
        Some(Value::Object(o)) => {
            let lists = o
                .get("private_lists")
                .ok_or_else(|| Error::raised("KeyError"))?;
            py::iterate(lists)
        }
        _ => Ok(Vec::new()),
    }
}

fn opens(tell: &Value) -> Result<bool, Error> {
    Ok(truthy(tell) && truthy(py::get_opt(tell, "open")?.unwrap_or(&Value::Null)))
}

/// `unnamed(c, project, tell)`: lists that could get such issues, and nobody has said who can
/// read them. One may have been connected since.
pub fn unnamed(c: &Store, project: &Value, tell: &Value) -> Result<Vec<Value>, Error> {
    if !opens(tell)? {
        return Ok(Vec::new());
    }
    let said = named(tell)?;
    let mut out = Vec::new();
    for r in writable(c, &c.need_value("project", project)?)? {
        let id = at(&r, "id")?;
        if name(at(&r, "provider")?)?.is_some() && !said.iter().any(|x| py::eq(x, id)) {
            out.push(id.clone());
        }
    }
    Ok(out)
}

/// `valid(value)`: true, false or the lists of which the owner says who reads them.
pub fn valid(value: &Value) -> bool {
    if value.is_boolean() {
        return true;
    }
    let lists = match value {
        Value::Object(o) if o.len() == 1 => o.get("private_lists"),
        _ => None,
    };
    let Some(Value::Array(lists)) = lists else {
        return false;
    };
    let mut seen = std::collections::BTreeSet::new();
    !lists.is_empty()
        && lists
            .iter()
            .all(|x| x.as_str().is_some_and(|x| seen.insert(x)))
}

fn dumps(v: &Value) -> String {
    py::dumps(
        v,
        &Dumps {
            indent: None,
            sort_keys: false,
            compact: false,
            unicode: false,
        },
    )
}

/// `check(c, project, tell)`: only the owner can know who reads a list in Linear or Jira. Each is
/// named, so that the yes covers no other one.
pub fn check(c: &Store, project: &Value, tell: &Value) -> Result<(), Error> {
    let mut lists = Vec::new();
    for r in writable(c, &c.need_value("project", project)?)? {
        if name(at(&r, "provider")?)?.is_some() {
            let id = at(&r, "id")?.clone();
            py::hashable(&id)?;
            if !lists.contains(&id) {
                lists.push(id);
            }
        }
    }
    let said = named(tell)?;
    for x in &said {
        py::hashable(x)?;
    }
    let mut sorted = lists.clone();
    ticket_start::sort(&mut sorted)?;
    let mut names = Vec::new();
    for x in &sorted {
        names.push(text(x)?.to_string());
    }
    let joined = if names.is_empty() {
        "this project has none".to_string()
    } else {
        names.join(", ")
    };
    require(
        said.iter().all(|x| lists.iter().any(|l| py::eq(l, x))),
        "unknown_list",
        &format!(
            "private_lists takes lists in Linear or Jira that the factory may write to: {joined}."
        ),
    )?;
    let left = unnamed(c, project, tell)?;
    if !left.is_empty() {
        let mut all: Vec<Value> = left.into_iter().chain(said).collect();
        ticket_start::sort(&mut all)?;
        return Err(Error::new(
            "list_not_named",
            format!(
                "Linear and Jira do not say who can read a list, and what an agent noticed may be a security \
                 hole. If only people who may know of it can read these, the owner says so: \"open\":{{\"private_lists\":{}}}. \
                 Otherwise leave open out.",
                dumps(&Value::Array(all))
            ),
        ));
    }
    Ok(())
}

/// `effect(c, tell)`: what the owner is told before the yes.
pub fn effect(c: &Store, tell: &Value) -> Result<String, Error> {
    if !opens(tell)? {
        return Ok(String::new());
    }
    let mut said = " It opens an issue for each of its own tickets, also for security holes that an agent noticed. \
                    On GitHub only where the list is private."
        .to_string();
    for key in named(tell)? {
        let r = c.need_value("route", &key)?;
        let provider = name(at(&r, "provider")?)?.ok_or_else(|| Error::raised("KeyError"))?;
        said += &format!(
            " {provider} does not say who can read a list. With this yes you say that only people who may know of \
             such holes can read {} ({}).",
            py::str(at(&r, "id")?),
            py::str(at(&r, "target")?)
        );
    }
    Ok(said)
}

/// `_list(c, t)`: what was noticed during a ticket goes on that ticket's list, everything else on
/// the project's first one.
fn list(c: &Store, t: &Value) -> Result<Value, Error> {
    let lists = writable(c, &c.need_value("project", at(t, "project")?)?)?;
    require(!lists.is_empty(), "tracker_read_only", "")?;
    let home = noticed_route(c, t)?;
    for r in &lists {
        if py::eq(at(r, "id")?, &home) {
            return Ok(r.clone());
        }
    }
    Ok(lists[0].clone())
}

/// The ticket that a noticed one came from, or `{}`.
fn origin_of(c: &Store, t: &Value) -> Result<Value, Error> {
    let noticed = get(t, "noticed_in")?;
    let key = if truthy(noticed) {
        noticed.clone()
    } else {
        json!("")
    };
    Ok(c.get_value("ticket", &key)?.unwrap_or_else(|| json!({})))
}

fn noticed_route(c: &Store, t: &Value) -> Result<Value, Error> {
    let link = ticket_start::link(c, &origin_of(c, t)?)?;
    Ok(get(&link, "route")?.clone())
}

/// `str.isdigit()` where Rust can tell: ASCII. Anything else goes to Python before any effect.
fn isdigit(s: &str) -> Result<bool, Error> {
    if !s.is_ascii() {
        return Err(Error::new(FALLBACK, "non-ASCII issue number"));
    }
    Ok(!s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
}

/// `_words(c, t)`: for people. What an agent is told to check first is no news for them, and
/// nobody is called by name.
fn words(c: &Store, t: &Value) -> Result<String, Error> {
    let instructions = get(t, "instructions")?;
    let mut said = if truthy(instructions) {
        text(instructions)?.to_string()
    } else {
        String::new()
    };
    let source = at(t, "source")?;
    let mut lead;
    if py::eq(source, &json!(ticket_notice::SOURCE)) {
        let origin = origin_of(c, t)?;
        let mut number = if py::eq(&noticed_route(c, t)?, at(&list(c, t)?, "id")?) {
            let external = text(at(&origin, "external")?)?;
            external
                .split_once('/')
                .ok_or_else(|| Error::raised("IndexError"))?
                .1
                .to_string()
        } else {
            String::new()
        };
        if isdigit(&number)? {
            number = format!("#{number}");
        }
        said = said
            .split_once("\n\n")
            .map(|(_, rest)| rest.to_string())
            .unwrap_or_default();
        lead = format!(
            "An agent noticed this while it worked on {}.",
            if number.is_empty() {
                "another ticket"
            } else {
                &number
            }
        );
    } else if py::eq(source, &json!(OUTSIDE)) {
        let empty = json!({});
        let by = py::get_opt(t, "opened_by")?.unwrap_or(&empty);
        let place = py::get_opt(by, "place")?
            .cloned()
            .unwrap_or(json!("outside"));
        lead = format!("This was opened from {}.", text(&place)?);
        let link = py::get_opt(by, "link")?.unwrap_or(&Value::Null);
        if truthy(link) {
            lead += &format!(" {}", text(at(by, "link")?)?);
        }
    } else {
        lead = if truthy(get(t, "episode")?) {
            "An alert opened this."
        } else {
            "The factory opened this."
        }
        .to_string();
    }
    let stripped = py::strip(&said).to_string();
    let said = if !stripped.is_empty() {
        stripped
    } else {
        let value = at(t, "value")?;
        if !py::eq(value, at(t, "title")?) {
            text(value)?.to_string()
        } else {
            String::new()
        }
    };
    lead += " It goes on by itself as far as it may. To stop it, close this issue.";
    let (mut said, lead) = (
        said.replace('@', "@\u{200b}"),
        lead.replace('@', "@\u{200b}"),
    );
    let room = LONGEST as i64 - lead.chars().count() as i64;
    if said.chars().count() as i64 > room {
        // A negative room counts from the end, as a slice does.
        let n = said.chars().count() as i64;
        let cut = if room < 0 { (n + room).max(0) } else { room } as usize;
        said = said.chars().take(cut).collect::<String>() + "… (The rest is in the factory.)";
    }
    Ok([said, lead]
        .into_iter()
        .filter(|x| !x.is_empty())
        .collect::<Vec<_>>()
        .join("\n\n"))
}

fn failed(f: signals::Failed) -> Error {
    f.error
}

/// `open_one(c, t)`: write it down, then send it. Only where not everybody can read it: what was
/// noticed may be a security hole.
pub fn open_one(c: &mut Store, t: &Value) -> Result<i64, Error> {
    let tid = text(at(t, "id")?)?.to_string();
    let row = c
        .get(ticket_voice::KIND, &tid)?
        .unwrap_or_else(|| json!({}));
    let turned_down = py::get_opt(&row, "turned_down")?
        .cloned()
        .unwrap_or(json!(0));
    let tries = py::get_opt(&row, "tries")?.cloned().unwrap_or(json!(0));
    if truthy(get(&row, "issue")?) {
        // It was sent. The next complete read of the list shows it. It is never sent again while
        // that is open.
        let sent = c.need_value("effect", at(&row, "issue")?)?;
        let sync = c
            .get_value("sync", at(&sent, "route")?)?
            .unwrap_or_else(|| json!({}));
        let updated = py::get_opt(&sync, "updated")?.cloned().unwrap_or(json!(0));
        let late = py::lt(&py::add(at(&sent, "updated")?, &json!(UNSEEN))?, &updated)?;
        let problem = if late {
            json!("issue_not_seen")
        } else {
            Value::Null
        };
        ticket_voice::save(
            c,
            t,
            fields([
                ("next", json!(now() + UNSEEN)),
                ("tries", tries),
                ("problem", problem),
            ]),
        )?;
        return Ok(0);
    }
    let r = list(c, t)?;
    // Whatever only Python can say about the words is said before anything is sent.
    if let Err(e) = words(c, t)
        && e.code == FALLBACK
    {
        return Err(e);
    }
    let mut used = 1;
    if py::eq(at(&r, "provider")?, &json!("github")) {
        used += 1;
        // A whole company can read an "internal" one, and GitHub calls that private too.
        let path = format!("/repos/{}", text(at(&r, "target")?)?);
        let seen = signals::http(c, &r, &path, None, None, None).map_err(failed)?;
        let visibility = py::get_opt(&seen, "visibility")?
            .cloned()
            .unwrap_or(Value::Null);
        require(visibility == "private", "list_not_private", "")?;
    } else {
        let rule = c.need_value(ticket_start::KIND, at(t, "project")?)?;
        let tell = get(&rule, "tell")?;
        let id = at(&r, "id")?;
        require(
            named(tell)?.iter().any(|x| py::eq(x, id)),
            "list_not_named",
            "",
        )?;
    }
    let key = json!(dig(&json!([at(t, "id")?, turned_down]))?);
    let eid = signals::effect(c, &r, &json!("issue"), &key)?;
    let kept = match c.get(KIND, &eid)?.filter(truthy) {
        Some(kept) => kept,
        None => {
            let mut data = Map::new();
            data.insert("ticket".into(), at(t, "id")?.clone());
            data.insert("project".into(), at(t, "project")?.clone());
            data.insert("route".into(), at(&r, "id")?.clone());
            data.insert("title".into(), at(t, "title")?.clone());
            data.insert("text".into(), json!(words(c, t)?));
            c.put(KIND, &eid, &data, None)?
        }
    };
    let body = json!({"title": at(&kept, "title")?, "text": at(&kept, "text")?});
    let sent = signals::send(c, &r, &json!("issue"), &key, &body, None)?;
    let reason = py::get_opt(&sent, "reason")?.cloned().unwrap_or(json!(""));
    if py::eq(at(&sent, "state")?, &json!("uncertain"))
        && REFUSED.fullmatch(text(&reason)?).is_some()
    {
        c.delete(KIND, &eid)?;
        let more = py::add(&turned_down, &json!(1))?;
        ticket_voice::save(c, t, fields([("turned_down", more)]))?;
    }
    let reason = py::get_opt(&sent, "reason")?
        .cloned()
        .unwrap_or(Value::Null);
    let why = if truthy(&reason) {
        text(&reason)?.to_string()
    } else {
        "issue_not_opened".to_string()
    };
    require(
        !py::eq(at(&sent, "state")?, &json!("retry")) && c.get(KIND, &eid)?.is_some(),
        &why,
        "",
    )?;
    ticket_voice::save(
        c,
        t,
        fields([
            ("issue", json!(eid)),
            ("tries", json!(0)),
            ("problem", Value::Null),
            ("next", json!(now() + UNSEEN)),
        ]),
    )?;
    Ok(used)
}

fn fields<const N: usize>(pairs: [(&str, Value); N]) -> Map<String, Value> {
    pairs.into_iter().map(|(k, v)| (k.to_string(), v)).collect()
}

/// `found(c, r, key, body)`: the ticket of an issue that the factory did not know yet. A copy of
/// the mark finds none.
///
/// The tracker named the issue when it was opened. Only if that answer was lost, the first one
/// with the mark counts.
pub fn found(
    c: &Store,
    r: &Value,
    key: &Value,
    body: &str,
) -> Result<Option<(Value, Value)>, Error> {
    for m in MARK.finditer(body) {
        let mark = m.get(1).to_string();
        let row = c.get(KIND, &mark)?.unwrap_or_else(|| json!({}));
        let ticket = get(&row, "ticket")?;
        let ticket = if truthy(ticket) {
            ticket.clone()
        } else {
            json!("")
        };
        let Some(t) = c.get_value("ticket", &ticket)?.filter(truthy) else {
            continue;
        };
        let sent = c.get("effect", &mark)?.unwrap_or_else(|| json!({}));
        let state = get(&sent, "state")?;
        let issue = py::get_opt(&sent, "issue")?.unwrap_or(key);
        if py::eq(at(&row, "route")?, at(r, "id")?)
            && !truthy(get(&t, "external")?)
            && (state == "uncertain" || state == "delivered")
            && py::eq(issue, key)
        {
            return Ok(Some((t, row)));
        }
    }
    Ok(None)
}

/// `connect(c, t, row, external)`: from now on it is a ticket like any other. What it has to say
/// can be said at once.
pub fn connect(c: &mut Store, t: &Value, row: &Value, external: &Value) -> Result<Value, Error> {
    ticket_voice::save(
        c,
        t,
        fields([
            ("next", json!(0)),
            ("tries", json!(0)),
            ("problem", Value::Null),
        ]),
    )?;
    let mut data = t
        .as_object()
        .cloned()
        .ok_or_else(|| Error::raised("TypeError"))?;
    data.insert("external".into(), external.clone());
    data.insert("own_issue".into(), at(row, "id")?.clone());
    let id = text(at(t, "id")?)?.to_string();
    c.put("ticket", &id, &data, None)
}

/// `bare(text)`: the letters and digits of a text without marks, casefolded.
fn bare(s: &str) -> String {
    let (mut kept, mut from) = (String::new(), 0);
    for m in MARKS.finditer(s) {
        kept += &s[from..m.start()];
        from = m.end();
    }
    kept += &s[from..];
    casefold(&kept)
        .chars()
        .filter(|&ch| is_word(ch) && ch != '_')
        .collect()
}

/// `edited(r, body, row)`: whether somebody changed the text before the factory read it for the
/// first time. Trackers write signs in their own way.
pub fn edited(r: &Value, body: &str, row: &Value) -> Result<bool, Error> {
    let seen = if py::eq(at(r, "provider")?, &json!("jira")) {
        let doc = loads_str(body).map_err(|_| Error::raised("JSONDecodeError"))?;
        signals::plain(&doc)?
    } else {
        body.to_string()
    };
    Ok(bare(&seen) != bare(text(at(row, "text")?)?))
}

/// `close(c, r, key)`: in Linear and Jira the status closes it. On GitHub a label does not.
/// Asking twice does no harm.
pub fn close(c: &mut Store, r: &Value, key: &str) -> Result<Value, Error> {
    let number =
        crate::pylib::http_client::py_int(key).ok_or_else(|| Error::raised("ValueError"))?;
    let path = format!("/repos/{}/issues/{number}", py::str(at(r, "target")?));
    signals::http(c, r, &path, Some(&closed()), None, Some("PATCH")).map_err(failed)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Twin, show};

    /// One project with lists on GitHub, Linear and Jira, one that may not be written to and one
    /// that is off; another project without a tracker of its own. Tickets opened by the factory,
    /// through an agent outside, by an alert and by people.
    const SEED: &str = r#"
from core import digest
c = Context(home, "seed")
c.put("project", "shop", dict(tracker="gh-1", trackers=["lin-1", "jira-1", "gh-ro", "lin-off"]))
c.put("project", "bare", dict())
def route(i, provider, project="shop", actions=("sync", "issue"), enabled=True):
    c.put("route", i, dict(project=project, provider=provider, target=i + "/target", actions=list(actions), enabled=enabled))
route("gh-1", "github"); route("lin-1", "linear"); route("jira-1", "jira")
route("gh-ro", "github", actions=("sync",)); route("lin-off", "linear", enabled=False)
route("lin-3", "linear", project="bare"); route("lin-2", "linear", project="bare")
c.put("source", digest(["shop", "gh-1/42"]), dict(route="gh-1"))
c.put("source", digest(["shop", "lin-1/ABC-7"]), dict(route="lin-1"))
base = dict(project="shop", role="implementation", state="ready", title="Fix it", value="Fix it")
def ticket(i, **k):
    c.put("ticket", i, dict(base, **k))
ticket("orig", source="person", external="gh-1/42")
ticket("orig2", source="person", external="lin-1/ABC-7")
ticket("noticed", source="ticket.notice", noticed_in="orig",
       instructions="Check src/a.py first.\n\nThe cache keeps @alice's token in plain text.")
ticket("noticed2", source="ticket.notice", noticed_in="orig2", instructions="First.\n\nSecond part.")
ticket("noticed3", source="ticket.notice", instructions="Only a lead")
ticket("outside", source="outside", opened_by=dict(place="claude.ai", link="https://example.test/x"),
       instructions="  Please add a flag.  ")
ticket("outside2", source="outside", value="The value", instructions="")
ticket("alert", source="alert", episode="ep-1")
ticket("scan", source="mission.scan", value="Make it faster", title="Speed")
ticket("long", source="mission.scan", instructions="x" * 5000)
ticket("part", source="mission.scan", parent="scan")
ticket("released", source="assurance", release_request="r1")
ticket("person", source="person")
ticket("linked", source="mission.scan", external="gh-1/43")
ticket("landed", source="mission.scan", state="completed")
ticket("gone", source="mission.scan", state="superseded")
ticket("lead", source="guardrail.choose", role="foreman")
c.unlock()
c.close()
"#;

    const TICKETS: [&str; 17] = [
        "orig", "orig2", "noticed", "noticed2", "noticed3", "outside", "outside2", "alert", "scan",
        "long", "part", "released", "person", "linked", "landed", "gone", "lead",
    ];

    fn tells() -> Vec<Value> {
        vec![
            Value::Null,
            json!({}),
            json!({"open": false}),
            json!({"open": true}),
            json!({"open": {"private_lists": ["lin-1"]}}),
            json!({"open": {"private_lists": ["jira-1", "lin-1"]}}),
            json!({"open": {"private_lists": ["gh-1"]}}),
            json!({"open": {"private_lists": ["lin-off"]}}),
        ]
    }

    fn values() -> Vec<Value> {
        vec![
            json!(true),
            json!(false),
            json!(1),
            json!(null),
            json!("yes"),
            json!({}),
            json!({"private_lists": []}),
            json!({"private_lists": ["a"]}),
            json!({"private_lists": ["a", "a"]}),
            json!({"private_lists": ["a", 1]}),
            json!({"private_lists": "a"}),
            json!({"private_lists": ["a"], "more": 1}),
        ]
    }

    #[test]
    fn matches_python() {
        let twin = Twin::new();
        twin.python(SEED);
        let tickets = serde_json::to_string(&TICKETS).expect("json");
        let told = Value::Array(tells()).to_string();
        let said = Value::Array(values()).to_string();
        let code = format!(
            "import json, ticket_issue\nc = Context(home, 'r')\n\
             rule = dict(tell=dict(open=True))\n\
             for i in {tickets}:\n    t = c.need('ticket', i)\n\
             \x20   show(lambda: [ticket_issue.own(t), ticket_issue.missing(t, rule)])\n\
             \x20   show(lambda: ticket_issue._words(c, t))\n\
             for v in json.loads({said:?}):\n    show(lambda: ticket_issue.valid(v))\n\
             for p in ('shop', 'bare'):\n    for tell in json.loads({told:?}):\n\
             \x20       show(lambda: ticket_issue.unnamed(c, p, tell))\n\
             \x20       show(lambda: ticket_issue.check(c, p, tell))\n\
             \x20       show(lambda: ticket_issue.effect(c, tell))\n\
             for r, body, text in [\n\
             \x20   (dict(provider='github'), 'Fix it!\\n\\n<!-- mw-' + 'a' * 64 + ' -->', 'fix it'),\n\
             \x20   (dict(provider='github'), 'Fix it now', 'Fix it'),\n\
             \x20   (dict(provider='linear'), 'STRASSE', 'straße'),\n\
             \x20   (dict(provider='jira'), json.dumps(dict(type='doc', content=[dict(type='paragraph', content=[dict(type='text', text='Fix it')])])), 'Fix  it.'),\n\
             \x20   (dict(provider='jira'), 'not json', 'x'),\n\
             ]:\n    show(lambda: ticket_issue.edited(r, body, dict(text=text)))\n"
        );
        let want = twin.python(&code);
        let c = twin.store();
        let mut got = Vec::new();
        let rule = json!({"tell": {"open": true}});
        for i in TICKETS {
            let t = c.need_value("ticket", &json!(i)).expect("ticket");
            got.push(show((|| Ok(json!([own(&t)?, missing(&t, &rule)?])))()));
            got.push(show(words(&c, &t).map(Value::String)));
        }
        for v in values() {
            got.push(show(Ok(json!(valid(&v)))));
        }
        for p in ["shop", "bare"] {
            for tell in tells() {
                got.push(show(unnamed(&c, &json!(p), &tell).map(Value::Array)));
                got.push(show(check(&c, &json!(p), &tell).map(|()| Value::Null)));
                got.push(show(effect(&c, &tell).map(Value::String)));
            }
        }
        let doc = json!({"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Fix it"}]}]});
        let mark = format!("Fix it!\n\n<!-- mw-{} -->", "a".repeat(64));
        for (provider, body, text) in [
            ("github", mark.as_str(), "fix it"),
            ("github", "Fix it now", "Fix it"),
            ("linear", "STRASSE", "straße"),
            ("jira", &doc.to_string(), "Fix  it."),
            ("jira", "not json", "x"),
        ] {
            let r = json!({"provider": provider});
            got.push(show(
                edited(&r, body, &json!({"text": text})).map(Value::Bool),
            ));
        }
        assert_eq!(want, got);
        let text = Value::Array(got).to_string();
        for seen in [
            "#42",
            "list_not_named",
            "unknown_list",
            "@\u{200b}",
            "(The rest is in the factory.)",
        ] {
            assert!(text.contains(seen), "{seen}: {text}");
        }
    }
}
