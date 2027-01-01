//! `engine/intake_past.py`: where a project's past is kept: its tickets, its pull requests, and
//! the finished changes that name one.
//!
//! The factory only points. A session reads there what it is allowed to read, with the tools it
//! has. Nothing here is fetched.

use super::{credential_text, delivery, guardrail_answers, intake, signals, trackers};
use crate::py;
use crate::pylib::re::Regex;
use crate::pylib::text;
use mw_store::{Error, FALLBACK, Store};
use serde_json::{Map, Value, json};
use std::sync::LazyLock;

pub const COMMITS: usize = 3000;
pub const CHANGES: usize = 200;
pub const OF_ONE: usize = 20;
/// So much of a message is read. Most names stand in its first line or at its end.
const START: usize = 4000;
const END: usize = 2000;

static NUMBER: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[#!][1-9]\d{0,6}\b(?!\.\d)"));
/// In front of a number: another repository.
static PATH: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\w.-]+(?:/[\w.-]+){1,5}"));
static NAMED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?<![\w&/#])(?:(?:PR|MR|[Pp]ull [Rr]equest|[Mm]erge [Rr]equest) [1-9]\d{0,6}|(?P<team>[A-Z][A-Z0-9]{1,9})-[1-9]\d{0,6})\b(?!\.\d)",
        // In a link, the word before the number says what it is.
        r"|(?<=/)(?:pull|pulls|pull-requests|pullrequest|merge_requests|issues|issue|work_items|browse)/",
        r"(?:[1-9]\d{0,6}|(?P<linked>[A-Z][A-Z0-9]{1,9}-[1-9]\d{0,6}))\b",
    ))
});
/// Written like a ticket of a team, and never one.
static NO_TEAM: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        "AES|COVID|CVE|CWE|EC|ES|FY[0-9]*|GPT|H[12]|HTTP|IEC|IEEE|ISO|KB|MD|PEP|Q[1-4]|RFC|RS|RSA|SHA|SLA|TLS|UTF|WCAG",
    )
});
static SHORT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?:[\w.-]+@)?([\w.-]+\.[a-z]+):(?!//)([^\s:]+)"));
static TIDY: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\w./~+-]{3,300}"));

/// `str.isalnum()` of one character.
fn isalnum(ch: char) -> bool {
    text::is_word(ch) && ch != '_'
}

/// `s[:n]` in characters.
fn head(s: &str, n: usize) -> &str {
    s.char_indices().nth(n).map_or(s, |(i, _)| &s[..i])
}

/// `s[-n:]` in characters.
fn tail(s: &str, n: usize) -> &str {
    let count = s.chars().count();
    if count <= n {
        return s;
    }
    s.char_indices().nth(count - n).map_or("", |(i, _)| &s[i..])
}

fn leaks(text: &str) -> bool {
    !credential_text::values(text).is_empty()
}

/// `numbers(message)`: tickets and pull requests that a commit message names, in the common
/// ways. A hint, not a link. Positions are in bytes, which sort as Python's characters do.
pub fn numbers(message: &str) -> Vec<String> {
    let cut;
    let message = if message.chars().count() > START + END {
        cut = format!("{}\n{}", head(message, START), tail(message, END));
        cut.as_str()
    } else {
        message
    };
    let mut found: Vec<(usize, String)> = Vec::new();
    for m in NAMED.finditer(message) {
        if NO_TEAM.fullmatch(m.name("team").unwrap_or("")).is_some() {
            continue;
        }
        let name = m
            .name("linked")
            .filter(|s| !s.is_empty())
            .unwrap_or(m.as_str());
        found.push((m.start(), name.to_string()));
    }
    for m in NUMBER.finditer(message) {
        // Going back from the sign reads no letter twice. A search for the path from its start
        // would, for every letter.
        let mut start = m.start();
        while let Some(ch) = message[..start].chars().next_back() {
            if !(isalnum(ch) || "_./-".contains(ch)) {
                break;
            }
            start -= ch.len_utf8();
        }
        let path = message[start..m.start()].trim_start_matches(['.', '-']);
        let before = message[..start].chars().next_back();
        if !matches!(before, Some('&' | '#')) && (path.is_empty() || PATH.fullmatch(path).is_some())
        {
            let name = if leaks(path) {
                m.as_str().to_string()
            } else {
                format!("{path}{}", m.as_str())
            };
            found.push((start, name));
        }
    }
    found.sort();
    let mut names: Vec<String> = Vec::new();
    for (_, name) in found {
        if !names.contains(&name) {
            names.push(name);
        }
    }
    names.truncate(10);
    names
}

/// `str(Path(a, b))` for POSIX paths.
fn joined(a: &str, b: &str) -> String {
    let whole = if b.starts_with('/') {
        b.to_string()
    } else if b.is_empty() {
        a.to_string()
    } else {
        format!("{a}/{b}")
    };
    let root = if whole.starts_with("//") && !whole.starts_with("///") {
        "//"
    } else if whole.starts_with('/') {
        "/"
    } else {
        ""
    };
    let parts: Vec<&str> = whole
        .split('/')
        .filter(|x| !x.is_empty() && *x != ".")
        .collect();
    if root.is_empty() && parts.is_empty() {
        return ".".into();
    }
    format!("{root}{}", parts.join("/"))
}

/// `address(path)`: where people find this repository. The mirror often comes from a checkout,
/// and that one knows the address.
pub fn address(path: &str) -> Result<Option<String>, Error> {
    let mut path = path.to_string();
    for _ in 0..4 {
        let found = match delivery::git(&path, &["config", "--local", "--get", "remote.origin.url"])
        {
            Ok(found) => found,
            Err(e) if guardrail_answers::unreadable(&e) => return Ok(None),
            Err(e) => return Err(e),
        };
        if !found.contains("://")
            && let Some(short) = SHORT.fullmatch(&found)
        {
            return Ok(tidy(&format!("{}/{}", short.get(1), short.get(2))));
        }
        if found.contains("://") && !found.starts_with("file:") {
            let url = match signals::urlsplit(&found, true) {
                Ok(url) => url,
                Err(e) if py::raised(&e, "ValueError") => return Ok(None),
                Err(e) => return Err(e),
            };
            if url.netloc.contains('[') {
                // Python checks a bracketed host. An IPv6 address has a colon, which no address
                // here keeps, and anything else is not valid: both give none. Only another
                // kind of bracketed host could count.
                return match url.hostname() {
                    Some(host) if !host.contains(':') => {
                        Err(Error::new(FALLBACK, "bracketed host"))
                    }
                    _ => Ok(None),
                };
            }
            if !url.netloc.is_ascii() {
                return Err(Error::new(FALLBACK, "non-ASCII host"));
            }
            return Ok(url
                .hostname()
                .and_then(|host| tidy(&format!("{host}{}", url.path))));
        }
        path = joined(&path, found.strip_prefix("file://").unwrap_or(&found));
    }
    Ok(None)
}

fn tidy(text: &str) -> Option<String> {
    let text = text.trim_matches('/');
    let text = text.strip_suffix(".git").unwrap_or(text);
    (TIDY.fullmatch(text).is_some() && !leaks(text)).then(|| text.to_string())
}

/// `_log(mirror, *which)`: each commit, its time and what its message says.
fn log(mirror: &str, which: &[&str]) -> Result<Vec<(String, i64, String)>, Error> {
    let mut args = vec!["log", "-z", "--format=%H %ct %B"];
    args.extend_from_slice(which);
    let out = delivery::git_bytes(mirror, &args, None)?;
    let decoded = String::from_utf8_lossy(&out);
    let mut rows = Vec::new();
    for entry in decoded.split('\0') {
        let mut parts = entry.splitn(3, ' ');
        let revision = parts.next().unwrap_or("").to_string();
        let at = parts.next().unwrap_or("");
        let message = parts.next().unwrap_or("").to_string();
        if !at.is_empty() && at.chars().all(|ch| text::digit(ch).is_some()) {
            let n = crate::pylib::http_client::py_int(at)
                .and_then(|n| i64::try_from(n).ok())
                .ok_or_else(|| Error::new(FALLBACK, "commit time beyond 64 bits"))?;
            rows.push((revision, n, message));
        }
    }
    Ok(rows)
}

fn title(message: &str) -> String {
    let first = message.split('\n').next().unwrap_or("");
    let shown: String = head(first, 2000)
        .chars()
        .filter(|&ch| !intake::hidden(ch))
        .collect();
    let title = py::split(&shown).join(" ");
    if leaks(&title) {
        String::new()
    } else {
        head(&title, 200).to_string()
    }
}

fn mirrors(p: &Value) -> Result<Vec<(String, String)>, Error> {
    let Value::Object(m) = py::item(p, "mirrors")? else {
        return Err(Error::raised("AttributeError"));
    };
    let mut out = Vec::new();
    for (repo, mirror) in m {
        let mirror = mirror.as_str().ok_or_else(|| Error::raised("TypeError"))?;
        out.push((repo.clone(), mirror.to_string()));
    }
    out.sort();
    Ok(out)
}

/// What `changes` returns: the changes shown, how many name one, how many commits were read and
/// the repositories that could not be read.
pub type Changes = (Vec<Value>, usize, usize, Vec<String>);

/// `changes(p, tasks=())`: finished changes that name a ticket or a pull request: those of the
/// given tasks first, then the newest.
pub fn changes(p: &Value, tasks: &[Value]) -> Result<Changes, Error> {
    let (mut rows, mut total, mut unreadable) = (Vec::new(), 0, Vec::new());
    let branch = py::item(p, "branch")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?;
    for (repo, mirror) in mirrors(p)? {
        // A merge can hold hundreds of commits. Its own and the last few lead to where people
        // talked about it.
        let mut first: Vec<(String, Value)> = Vec::new();
        for task in tasks {
            if py::within(task, &json!("did"))? || !py::eq(py::item(task, "repo")?, &json!(repo)) {
                continue;
            }
            let mut revisions = vec![py::item(task, "done")?.clone()];
            if let Some(holds) = py::get_opt(task, "holds")? {
                revisions.extend(py::iterate(holds)?.into_iter().take(OF_ONE));
            }
            for revision in revisions {
                let revision = revision
                    .as_str()
                    .ok_or_else(|| Error::new(FALLBACK, "revision not text"))?;
                let id = py::item(task, "id")?.clone();
                match first.iter_mut().find(|(r, _)| r == revision) {
                    Some(entry) => entry.1 = id,
                    None => first.push((revision.to_string(), id)),
                }
            }
        }
        let head = format!("refs/heads/{branch}");
        let mut found = match log(&mirror, &["-n", &COMMITS.to_string(), &head]) {
            Ok(found) => found,
            Err(e) if guardrail_answers::unreadable(&e) => {
                unreadable.push(repo);
                continue;
            }
            Err(e) => return Err(e),
        };
        total += found.len();
        let older: Vec<&str> = first
            .iter()
            .map(|(r, _)| r.as_str())
            .filter(|r| !found.iter().any(|(seen, _, _)| seen == r))
            .collect();
        if !older.is_empty() {
            let mut which = vec!["--no-walk"];
            which.extend(older);
            match log(&mirror, &which) {
                Ok(more) => found.extend(more),
                // A rewritten history no longer has them. The rest still helps.
                Err(e) if guardrail_answers::unreadable(&e) => {}
                Err(e) => return Err(e),
            }
        }
        for (revision, at, message) in found {
            let named = numbers(&message);
            if named.is_empty() {
                continue;
            }
            let mut row = Map::new();
            row.insert("repo".into(), json!(repo));
            row.insert("commit".into(), json!(revision));
            row.insert("at".into(), json!(at));
            row.insert("names".into(), json!(named));
            row.insert("title".into(), json!(title(&message)));
            if let Some((_, id)) = first.iter().find(|(r, _)| *r == revision) {
                row.insert("task".into(), id.clone());
            }
            rows.push(Value::Object(row));
        }
    }
    // A stable sort, as Python's: tasks first, then the newest.
    rows.sort_by_key(|row| (row.get("task").is_none(), -row["at"].as_i64().unwrap_or(0)));
    let named = rows.len();
    rows.truncate(CHANGES);
    Ok((rows, named, total, unreadable))
}

/// `view(c, p, tasks=())`.
pub fn view(c: &Store, p: &Value, tasks: &[Value]) -> Result<Value, Error> {
    let (found, named, total, unreadable) = changes(p, tasks)?;
    let mut lists = Vec::new();
    for key in trackers::of(p)? {
        let Some(route) = c.get_value("route", &key)?.filter(py::truthy) else {
            continue;
        };
        let target = py::get_opt(&route, "target")?;
        if matches!(target, Some(Value::String(_))) {
            lists.push(json!({"id": key, "provider": py::item(&route, "provider")?,
                              "where": target}));
        }
    }
    let mut repositories = Vec::new();
    for (repo, mirror) in mirrors(p)? {
        let mut row = json!({"repo": repo});
        if let Some(where_) = address(&mirror)? {
            row["address"] = json!(where_);
        }
        repositories.push(row);
    }
    let mut out = json!({"repositories": repositories, "issues": lists, "changes": found,
                         "named": named, "looked_through": total});
    if !unreadable.is_empty() {
        out["unreadable"] = json!(unreadable);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Twin, show};

    /// Commit messages that name tickets and pull requests in every way `numbers` reads, and
    /// some that only look like it.
    fn messages() -> Vec<String> {
        let mut out: Vec<String> = [
            "Fix #12",
            "Fix checkout (#12)\n\nCloses #12 and acme/lib#4.",
            "a&#35; b##5 c#0 d#01 #1234567 #12345678 #5.3 #5. !42",
            "org/repo!7 see x_y/z.w-v#8 and .-/a/b#9 -.a/b#10 ./c#11",
            "a/b/c/d/e/f/g#11 a/b/c/d/e/f#12 /#13 a/#14 a//b#15",
            "PR 7, pull request 8, Pull Request 9, merge request 10, MR 11, xPR 12, &PR 13, /PR 14, #PR 15, PR 0",
            "ABC-12 CVE-2021-44228 FY2024-3 H1-2 Q3-4 SHA-256 UTF-8 AB-0 A-1 ABCDEFGHIJK-1 ENG-7.5 ENG-7 eng-8",
            "https://x/pull/9 https://x/pulls/10 https://jira/browse/ENG-4 https://gl/merge_requests/3 \
             https://x/issues/0 https://x/work_items/12 https://x/pull-requests/5 https://x/pullrequest/6 \
             https://x/issue/7 https://jira/browse/CVE-9 https://x/pull/9.1",
            "\u{dc}n\u{ef}code/repo#5 \u{e9}#6 na\u{ef}ve-x/y#7 \u{661}\u{662}#3 x\u{b2}#4 \u{3b1}\u{3b2}/\u{3b3}#8",
            "#1 #2 #3 #4 #5 #6 #7 #8 #9 #10 #11 #12 #1",
            "",
            "#",
            "PR 12 #12 pull/12",
        ]
        .iter()
        .map(|s| s.to_string())
        .collect();
        out.push(concat!("org/np", "m_", "aaaaaaaaaaaaaaaaaaaaaaaa#5 and #6").to_string());
        out.push(format!(
            "ENG-1 start {} #77 middle {}\u{e9} end PR 5",
            "x ".repeat(1999),
            "y\u{e9} ".repeat(1500)
        ));
        out.push(format!("{}#1 {}", "\u{e9}".repeat(3999), "z".repeat(2002)));
        out.push(format!("{}#2", "a".repeat(6001)));
        out
    }

    #[test]
    fn numbers_match_python() {
        let twin = Twin::new();
        let messages = messages();
        std::fs::write(
            twin.home.join("messages.json"),
            serde_json::to_string(&messages).expect("json"),
        )
        .expect("write");
        let want = twin.python(
            "import intake_past, json\n\
             for m in json.loads((home / 'messages.json').read_text()):\n    show(intake_past.numbers, m)\n",
        );
        let got: Vec<Value> = messages
            .iter()
            .map(|m| show(Ok(json!(numbers(m)))))
            .collect();
        assert_eq!(want, got);
        let text = Value::Array(got).to_string();
        for seen in [
            "acme/lib#4",
            "\"ENG-4\"",
            "\"PR 7\"",
            "\"ENG-1\"",
            "\"PR 5\"",
        ] {
            assert!(text.contains(seen), "{seen}: {text}");
        }
    }

    /// Repositories that name where people find them in every way `address` reads: directly,
    /// through checkouts, too far away, or not at all.
    const REMOTES: &str = r#"
import os, subprocess
ENV = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")
base = home / "remotes"
base.mkdir()
def repo(name, origin=None):
    path = base / name
    subprocess.run(["git", "init", "-q", str(path)], env=ENV, check=True)
    if origin is not None:
        subprocess.run(["git", "-C", str(path), "config", "remote.origin.url", origin], env=ENV, check=True)
    return str(path)
a = repo("a", "git@github.com:acme/app.git")
names = [a, repo("b", "https://User:pw@GitHub.COM/Acme/Docs.git/"), repo("c", a),
         repo("d", "file://" + str(base / "c")), repo("e", "../a")]
f = a
for n in range(5):
    f = repo(f"f{n}", f)
names += [f, repo("g"), str(base / "missing"), repo("i", "ssh://git@[::1]:22/x"),
          repo("j", "https://host.example/a b"), repo("k", "host.example:"), repo("l", "https://example.com"),
          repo("m", "http:///path"), repo("n", "ftp://h.io/" + "np" + "m_" + "a" * 24),
          repo("p", "file:relative"), repo("q", "git@host.io:org/repo"), repo("r", "me@host.io://x"),
          repo("s", "https://h.io/x?y=1#z"), repo("t", "host.io:org/repo.git/"), repo("u", "/"),
          repo("v", "https://[::1]:8/x"), repo("w", "https://[bad/x"), repo("x", "  https://h.io/t  "),
          repo("y", "git@h.io:a:b"), repo("z", "https://h.io:99/org/z.git")]
print(json.dumps(names))
"#;

    #[test]
    fn address_matches_python() {
        let twin = Twin::new();
        let seeded = twin.python(&format!("import json\n{REMOTES}"));
        let paths: Vec<String> = serde_json::from_value(seeded[0].clone()).expect("paths");
        let want = twin.python(&format!(
            "import intake_past\nfor p in {}:\n    show(intake_past.address, p)\n",
            seeded[0]
        ));
        let got: Vec<Value> = paths
            .iter()
            .map(|p| show(address(p).map(|a| json!(a))))
            .collect();
        assert_eq!(want, got);
        let text = Value::Array(got).to_string();
        for seen in [
            "github.com/acme/app",
            "github.com/Acme/Docs",
            "host.io/org/repo",
            "example.com",
        ] {
            assert!(text.contains(seen), "{seen}: {text}");
        }
        // A bracketed host Python accepts and Rust cannot check declines before any effect.
        let dir = twin.home.join("remotes/future");
        let git = |args: &[&str]| {
            std::process::Command::new("git")
                .args(args)
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .status()
                .expect("git")
        };
        git(&["init", "-q", dir.to_str().expect("path")]);
        git(&[
            "-C",
            dir.to_str().expect("path"),
            "config",
            "remote.origin.url",
            "https://[v1.x]/r",
        ]);
        let declined = address(dir.to_str().expect("path")).expect_err("declines");
        assert_eq!(declined.code, FALLBACK);
    }

    /// Two repositories with history that names tickets, one that is gone, tasks of every kind
    /// and lists of tickets with and without a place.
    const HISTORY: &str = r#"
import os, subprocess
base = home / "history"
base.mkdir()
clock = [1766000000]
def git(path, *args):
    clock[0] += 100
    env = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
               GIT_AUTHOR_DATE=f"{clock[0]} +0000", GIT_COMMITTER_DATE=f"{clock[0]} +0000")
    out = subprocess.run(["git", "-c", "user.name=F", "-c", "user.email=f@example.invalid", "-C", str(path), *args],
                         env=env, check=True, capture_output=True)
    return out.stdout.decode().strip()
def repo(name):
    path = base / name
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    return path
app, lib = repo("app"), repo("lib")
git(app, "remote", "add", "origin", "git@github.com:acme/app.git")
made = {}
for n, message in enumerate(["Start", "Fix checkout (#12)", "ENG-7: cache\n\nCloses acme/lib#4",
                             "Rotate the password: hunter2xyz (#3)", "Nothing named",
                             "\u200bHidden\u00a0title  #5 " + "t" * 300, "Merge pull request #15"]):
    git(app, "commit", "-q", "--allow-empty", "-m", message)
    made[n] = git(app, "rev-parse", "HEAD")
git(app, "checkout", "-q", "-b", "side")
git(app, "commit", "-q", "--allow-empty", "-m", "Side work for OPS-2")
made["side"] = git(app, "rev-parse", "HEAD")
git(app, "checkout", "-q", "main")
git(lib, "commit", "-q", "--allow-empty", "-m", "Lib #1")
made["lib"] = git(lib, "rev-parse", "HEAD")
c = Context(home, "seed")
c.put("project", "demo", dict(mirrors={"app": str(app), "lib": str(lib), "gone": str(base / "gone")}, branch="main",
                              tracker="t1", trackers=["t2", "t3", "t4"]))
c.put("route", "t1", dict(provider="github", target="acme/app"))
c.put("route", "t2", dict(provider="linear", target={"team": "ENG"}))
c.put("route", "t4", dict(provider="jira"))
c.unlock()
c.close()
tasks = [dict(id="t-fix", repo="app", done=made[1]), dict(id="t-side", repo="app", done=made["side"]),
         dict(id="t-merge", repo="app", done=made[6], holds=[made[2], made[1], made[6]]),
         dict(id="t-did", repo="app", done=made[3], did="Rotated by hand."),
         dict(id="t-lost", repo="lib", done="0" * 40, holds=[made["lib"]])]
print(json.dumps(tasks))
"#;

    #[test]
    fn view_matches_python() {
        let twin = Twin::new();
        let seeded = twin.python(&format!("import json\n{HISTORY}"));
        let tasks = seeded[0].as_array().expect("tasks").clone();
        let want = twin.python(&format!(
            "import intake_past, json\nc = Context(home, 'r')\np = c.get('project', 'demo')\n\
             tasks = json.loads({:?})\n\
             show(lambda: intake_past.view(c, p, tasks))\nshow(lambda: intake_past.view(c, p))\n\
             show(lambda: intake_past.changes(p, tasks))\n",
            seeded[0].to_string()
        ));
        let c = twin.store();
        let p = c
            .get_value("project", &json!("demo"))
            .expect("get")
            .expect("project");
        let got = vec![
            show(view(&c, &p, &tasks)),
            show(view(&c, &p, &[])),
            show(
                changes(&p, &tasks)
                    .map(|(rows, named, total, gone)| json!([rows, named, total, gone])),
            ),
        ];
        assert_eq!(want, got);
        let text = Value::Array(got).to_string();
        for seen in [
            "\"t-side\"",
            "\"OPS-2\"",
            "\"unreadable\":[\"gone\"]",
            "\"title\":\"\"",
            "acme/lib#4",
        ] {
            assert!(text.contains(seen), "{seen}: {text}");
        }
    }
}
