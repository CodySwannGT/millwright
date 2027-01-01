//! `engine/response_edits.py`: a bounded edit channel for native clients that cannot run a nested
//! filesystem sandbox. Helper only.

use super::scopes;
use crate::py::json::loads_str;
use crate::py::text::{splitlines, strip};
use crate::py::value::{getitem, os_error};
use crate::py::{self};
use mw_core::sha256_hex;
use mw_store::{Error, require};
use serde_json::{Map, Value, json};
use std::path::PathBuf;

/// `NOTICED`: where a list of what the agent noticed begins.
pub static NOTICED: std::sync::LazyLock<crate::pylib::re::Regex> =
    std::sync::LazyLock::new(|| crate::pylib::re::Regex::new(r#"\{\s*"noticed"\s*:"#));

pub const PROMPT: &str = concat!(
    "Return only JSON of the form ",
    r#"{"edits":[{"path":"repo/file","before":"exact existing text","after":"replacement"}]}. "#,
    "Each nonempty before must occur exactly once at its step. Use only the supplied text files. ",
    "Do not call tools, run commands or write files. The factory applies and verifies the requested changes."
);

/// `Path(paths[repo]) / rel` for `name = "repo/rel"`; ValueError without a slash, KeyError for an
/// unknown repository.
fn file(paths: &Value, name: &str) -> Result<PathBuf, Error> {
    let (repo, rel) = name
        .split_once('/')
        .ok_or_else(|| Error::raised("ValueError"))?;
    match getitem(paths, repo)? {
        Value::String(root) => Ok(PathBuf::from(root).join(rel)),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `offer(scope, paths, prior)`: the in-scope text files a client may edit by reply.
pub fn offer(scope: &Value, paths: &Value, prior: &Value) -> Result<Value, Error> {
    let Value::Object(prior_map) = prior else {
        return Err(Error::new(
            mw_store::FALLBACK,
            "prior tree that is not a dict",
        ));
    };
    let mut names: Vec<&String> = prior_map.keys().collect();
    names.sort();
    let mut files = Map::new();
    let mut remaining: i64 = 128 << 10;
    for name in names {
        if !scopes::matches(name, scope)? {
            continue;
        }
        let path = file(paths, name)?;
        let meta = std::fs::metadata(&path).map_err(|e| os_error(&e))?;
        remaining -= meta.len() as i64;
        require(remaining >= 0, "response_scope_too_large", "")?;
        let raw = std::fs::read(&path).map_err(|e| os_error(&e))?;
        let expected = match &prior_map[name.as_str()] {
            Value::Array(a) => a
                .first()
                .cloned()
                .ok_or_else(|| Error::raised("IndexError"))?,
            Value::Object(_) => return Err(Error::raised("KeyError")),
            Value::String(s) => json!(
                s.chars()
                    .next()
                    .ok_or_else(|| Error::raised("IndexError"))?
                    .to_string()
            ),
            _ => return Err(Error::raised("TypeError")),
        };
        require(
            py::eq(&json!(sha256_hex(&raw)), &expected) && !raw.contains(&0),
            "response_source_changed",
            "",
        )?;
        let text = String::from_utf8(raw).map_err(|_| Error::new("response_text_required", ""))?;
        files.insert(name.clone(), json!(text));
    }
    require(!files.is_empty(), "response_scope_empty", "")?;
    Ok(json!({"instructions": PROMPT, "files": files}))
}

/// The exceptions `apply` turns into `invalid_response_edits` (KeyError, TypeError, ValueError
/// and its decode subclasses, AttributeError, StopIteration, RecursionError).
fn caught(e: &Error) -> bool {
    matches!(
        e.exception.as_deref(),
        Some(
            "KeyError"
                | "TypeError"
                | "ValueError"
                | "AttributeError"
                | "StopIteration"
                | "RecursionError"
                | "JSONDecodeError"
                | "UnicodeDecodeError"
        )
    )
}

/// `json.loads(text)` inside `apply`: anything Python would not parse, or would parse into values
/// Rust cannot hold, is a malformed reply here (the client has already run; no fallback).
fn parse(text: &str) -> Result<Value, Error> {
    loads_str(text).map_err(|_| Error::raised("ValueError"))
}

/// `apply(provider, raw, offer, paths)`: apply a client's reply of exact-text edits to the files it
/// was offered.
pub fn apply(provider: &str, raw: &str, offer: &Value, paths: &Value) -> Result<(), Error> {
    match apply_inner(provider, raw, offer, paths) {
        Err(e) if caught(&e) => Err(Error::new("invalid_response_edits", "")),
        other => other,
    }
}

fn apply_inner(provider: &str, raw: &str, offer: &Value, paths: &Value) -> Result<(), Error> {
    let reply = if provider == "codex" {
        let mut lines = Vec::new();
        for line in splitlines(raw) {
            if !strip(line).is_empty() {
                lines.push(parse(line)?);
            }
        }
        let mut found = None;
        for x in lines.iter().rev() {
            let item = getitem(x, "type")?;
            if py::eq(item, &json!("item.completed"))
                && py::eq(
                    getitem(getitem(x, "item")?, "type")?,
                    &json!("agent_message"),
                )
            {
                found = Some(getitem(getitem(x, "item")?, "text")?.clone());
                break;
            }
        }
        found.ok_or_else(|| Error::raised("StopIteration"))?
    } else {
        getitem(&parse(raw)?, "result")?.clone()
    };
    let Value::String(reply) = reply else {
        return Err(Error::raised("TypeError"));
    };
    // What an agent noticed belongs into the same object. When it follows as another one, the
    // edits still count.
    let text = strip(&reply);
    let (result, end) =
        crate::py::json::raw_decode(text).map_err(|_| Error::raised("ValueError"))?;
    let rest = strip(&text[end..]);
    require(
        rest.is_empty() || NOTICED.match_(rest).is_some(),
        "invalid_response_edits",
        "",
    )?;
    let ok = matches!(&result, Value::Object(m)
        if m.contains_key("edits") && m.keys().all(|k| k == "edits" || k == "noticed"));
    require(ok, "invalid_response_edits", "")?;
    let edits = &result["edits"];
    let ok = matches!(edits, Value::Array(a) if !a.is_empty() && a.len() <= 128);
    require(ok, "invalid_response_edits", "")?;
    let files = getitem(offer, "files")?;
    let mut changed: Vec<(String, String)> = Vec::new();
    for item in edits.as_array().into_iter().flatten() {
        let ok = matches!(item, Value::Object(m)
            if m.len() == 3
                && ["path", "before", "after"].iter().all(|k| m.contains_key(*k))
                && m.values().all(Value::is_string));
        require(ok, "invalid_response_edits", "")?;
        let name = item["path"].as_str().unwrap_or_default();
        let old = item["before"].as_str().unwrap_or_default();
        let new = item["after"].as_str().unwrap_or_default();
        let offered = match files {
            Value::Object(m) => m.contains_key(name),
            _ => return Err(Error::raised("TypeError")),
        };
        require(
            offered && !old.is_empty() && old != new && !new.contains('\0'),
            "invalid_response_edits",
            "",
        )?;
        let text = match changed.iter().find(|(n, _)| n == name) {
            Some((_, t)) => t.clone(),
            None => match getitem(files, name)? {
                Value::String(s) => s.clone(),
                _ => return Err(Error::raised("AttributeError")),
            },
        };
        require(
            text.matches(old).count() == 1,
            "ambiguous_response_edit",
            "",
        )?;
        let next = text.replacen(old, new, 1);
        let size = py::len(&next);
        match changed.iter_mut().find(|(n, _)| n == name) {
            Some(entry) => entry.1 = next,
            None => changed.push((name.to_string(), next)),
        }
        require(size <= 256 << 10, "response_scope_too_large", "")?;
    }
    for (name, data) in &changed {
        let path = file(paths, name)?;
        let current = std::fs::read(&path).map_err(|e| os_error(&e))?;
        let offered = getitem(files, name)?
            .as_str()
            .unwrap_or_default()
            .as_bytes();
        require(current == offered, "response_source_changed", "")?;
        std::fs::write(&path, data.as_bytes()).map_err(|e| os_error(&e))?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};

    /// Each case runs in a fresh directory holding `tree` (relative path -> text); the outcome
    /// records the result and the tree afterwards.
    #[test]
    fn matches_python_vectors() {
        for (n, case) in vectors("response_edits").into_iter().enumerate() {
            let dir =
                std::env::temp_dir().join(format!("mw-response-edits-{}-{n}", std::process::id()));
            let _ = std::fs::remove_dir_all(&dir);
            for (rel, text) in case["tree"].as_object().unwrap() {
                let p = dir.join(rel);
                std::fs::create_dir_all(p.parent().unwrap()).unwrap();
                std::fs::write(p, text.as_str().unwrap()).unwrap();
            }
            let root = dir.to_str().unwrap().to_string();
            let paths = json!({"app": format!("{root}/app"), "lib": format!("{root}/lib")});
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "offer" => offer(&a[0], &paths, &a[1]),
                _ => apply(
                    a[0].as_str().unwrap(),
                    a[1].as_str().unwrap(),
                    &a[2],
                    &paths,
                )
                .map(|()| Value::Null),
            };
            let mut after = Map::new();
            for (rel, _) in case["tree"].as_object().unwrap() {
                after.insert(
                    rel.clone(),
                    json!(std::fs::read_to_string(dir.join(rel)).unwrap()),
                );
            }
            let got = got.map(|v| json!({"result": v, "after": after}));
            let _ = std::fs::remove_dir_all(&dir);
            check(&case, got);
        }
    }

    #[test]
    fn offers_and_replies_are_bounded() {
        let dir = std::env::temp_dir().join(format!("mw-response-bounds-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(dir.join("app")).unwrap();
        let paths = json!({"app": dir.join("app").to_str().unwrap()});
        // At most 128 KiB of offered files.
        let big = "x".repeat(140_000);
        std::fs::write(dir.join("app/a.py"), &big).unwrap();
        let prior = json!({"app/a.py": [sha256_hex(big.as_bytes())]});
        let e = offer(&json!(["app/*"]), &paths, &prior).unwrap_err();
        assert_eq!(e.code, "response_scope_too_large");
        // At most 256 Ki characters per edited file, checked after each edit.
        std::fs::write(dir.join("app/a.py"), "x = 1").unwrap();
        let offered = json!({"files": {"app/a.py": "x = 1"}});
        let edit = json!({"edits": [{"path": "app/a.py", "before": "x = 1", "after": "y".repeat(300_000)}]});
        let raw = json!({"result": edit.to_string()}).to_string();
        let e = apply("claude", &raw, &offered, &paths).unwrap_err();
        assert_eq!(e.code, "response_scope_too_large");
        assert_eq!(
            std::fs::read_to_string(dir.join("app/a.py")).unwrap(),
            "x = 1"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }
}
