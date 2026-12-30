//! Port of `engine/readiness_inventory.py`: index-time observations of repository guidance and
//! possible access dependencies. Helper only: `knowledge` builds the observations, `capabilities`
//! and `readiness` read them.
//!
//! Calls into modules not in Rust yet are `pending`: `knowledge.git` (`inspect`) and
//! `delivery.heads` (`_current`, once a stored observation matches this platform and its pins).
//! A stored observation Rust cannot hold exactly goes to Python; these readers have no effects.

use super::embedded::{self as guides, Files};
use super::quality_inventory::SOURCE;
use crate::py;
use crate::pylib::re::Regex;
use crate::pylib::text;
use mw_core::{digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Map, Value, json};
use std::path::Path;
use std::sync::LazyLock;

// Count lexical references only. Never capture names, defaults or matched lines.
static ENVIRONMENT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::bytes(
        concat!(
            r"\b(?:(?:os\.environ|ENV)\s*(?:\[|\.(?:get|fetch)\s*\()|",
            r"(?:process|import\.meta)\.env\s*[.\[]|",
            r"(?:getenv|Getenv|LookupEnv|Deno\.env\.get|env::var|GetEnvironmentVariable)\s*\()",
            r"|\$\{[A-Z_][A-Z0-9_]*[}:]"
        ),
        false,
    )
});
static CI_SECRET: LazyLock<Regex> = LazyLock::new(|| {
    Regex::bytes(
        r"\b(?:secrets\s*[.\[]|(?:secretKeyRef|secretRef|from_secret)\s*:)",
        false,
    )
});
static SENSITIVE: LazyLock<Regex> =
    LazyLock::new(|| Regex::icase(r"secret|password|credential|token"));

const FILES: i64 = 2048;
const BYTES: i64 = 8 * 1024 * 1024;
const FILE_BYTES: i64 = 256 * 1024;
const LOCATIONS: usize = 64;

/// `_LIMITS`, in Python's dict order.
pub fn limits() -> Value {
    json!({"files": FILES, "bytes": BYTES, "file_bytes": FILE_BYTES, "locations": LOCATIONS})
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

pub fn platform(root: &Path) -> Result<String, Error> {
    let inputs = [
        "skills/millwright/SKILL.md",
        "engine/embedded.py",
        "engine/readiness_inventory.py",
        "engine/quality_inventory.py",
        "engine/quality_git.py",
    ];
    let charter = guides::charter(root)?;
    let mut digests = Vec::new();
    for path in inputs {
        let full = root.join(path);
        let bytes = std::fs::read(&full).map_err(|e| guides::os_error(&e, Some(&full)))?;
        digests.push(json!(sha256_hex(&bytes)));
    }
    hash(&json!([charter, digests]))
}

pub fn start(root: &Path) -> Result<Value, Error> {
    Ok(json!({
        "platform": platform(root)?, "repositories": {}, "references": [],
        "coverage": {"files": 0, "bytes": 0, "skipped": 0, "over_budget": 0, "omitted_locations": 0},
    }))
}

/// `knowledge.git(path, *args)`.
fn knowledge_git(_path: &str, _args: &[&str]) -> Result<String, Error> {
    Err(crate::pending("knowledge.git"))
}

/// `d[key] += n` for an integer counter.
fn bump(d: &mut Value, key: &str, n: i64) -> Result<(), Error> {
    let current = py::item(d, key)?.clone();
    d[key] = py::add(&current, &json!(n))?;
    Ok(())
}

pub fn inspect(
    data: &mut Value,
    root: &Path,
    repo: &str,
    path: &str,
    revision: &str,
    files: &Files,
    skipped: &[Value],
) -> Result<(), Error> {
    // The text snapshot omits links and binary files. Check the small fixed set
    // of entry points too, including optional overrides. Match embed's byte limit.
    let mut args = vec![
        "--no-replace-objects",
        "ls-tree",
        "--name-only",
        "-z",
        revision,
        "--",
    ];
    args.extend(guides::PATHS);
    let listed = knowledge_git(path, &args)?;
    let unreadable = listed
        .split('\0')
        .any(|name| !name.is_empty() && files.get(name).is_none_or(|b| b.len() > 1 << 20));
    let result = if unreadable {
        json!({"state": "conflict", "reason": "unreadable_guidance"})
    } else {
        guides::inspect(files, root)?
    };
    let mut entry = Map::new();
    entry.insert("revision".into(), json!(revision));
    if let Value::Object(m) = result {
        for (k, v) in m {
            if k == "revision" {
                // `dict(revision=..., **result)` with a repeated keyword.
                return Err(Error::raised("TypeError"));
            }
            entry.insert(k, v);
        }
    }
    let repositories = py::item(data, "repositories")?;
    if !repositories.is_object() {
        return Err(Error::raised("TypeError"));
    }
    data["repositories"][repo] = Value::Object(entry);
    let coverage = py::item(data, "coverage")?;
    if !coverage.is_object() {
        return Err(Error::raised("TypeError"));
    }
    bump(&mut data["coverage"], "skipped", skipped.len() as i64)
}

/// `str.isprintable()`.
fn printable(s: &str) -> bool {
    s.chars().all(super::embedded_context::printable)
}

fn counter(stats: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::item(stats, key)?.clone())
}

/// Called for non-private text blobs in the existing deterministic index traversal.
pub fn observe(data: &mut Value, repo: &str, path: &str, raw: &[u8]) -> Result<(), Error> {
    let name = path.rsplit('/').next().unwrap_or(path);
    if !(SOURCE.is_match(path) || ["Dockerfile", "Makefile", "Jenkinsfile"].contains(&name)) {
        return Ok(());
    }
    let size = raw.len() as i64;
    {
        let stats = py::item(data, "coverage")?;
        if !stats.is_object() {
            return Err(Error::raised("TypeError"));
        }
    }
    if py::len(path) > 240 || !printable(path) || SENSITIVE.is_match(path) {
        return bump(&mut data["coverage"], "skipped", 1);
    }
    let stats = &data["coverage"];
    let full = py::cmp(&counter(stats, "files")?, &json!(FILES))
        .ok_or_else(|| Error::raised("TypeError"))?
        .is_ge()
        || size > FILE_BYTES
        || py::cmp(
            &py::add(&counter(stats, "bytes")?, &json!(size))?,
            &json!(BYTES),
        )
        .ok_or_else(|| Error::raised("TypeError"))?
        .is_gt();
    if full {
        return bump(&mut data["coverage"], "over_budget", 1);
    }
    bump(&mut data["coverage"], "files", 1)?;
    bump(&mut data["coverage"], "bytes", size)?;
    let latin: String = raw.iter().map(|&b| char::from(b)).collect();
    let lower = text::lower(path);
    for (kind, pattern) in [("environment", &*ENVIRONMENT), ("ci_secret", &*CI_SECRET)] {
        if kind == "ci_secret"
            && ![".yaml", ".yml", ".json", "jenkinsfile"]
                .iter()
                .any(|end| lower.ends_with(end))
        {
            continue;
        }
        let count = pattern.finditer(&latin).len();
        if count > 0 {
            let references = match py::item(data, "references")? {
                Value::Array(r) => r.len(),
                _ => return Err(Error::raised("AttributeError")),
            };
            if references < LOCATIONS {
                data["references"]
                    .as_array_mut()
                    .expect("list")
                    .push(json!({"repo": repo, "path": path, "kind": kind, "count": count}));
            } else {
                bump(&mut data["coverage"], "omitted_locations", 1)?;
            }
        }
    }
    Ok(())
}

/// `delivery.heads(p)`.
fn delivery_heads(_p: &Value) -> Result<Value, Error> {
    Err(crate::pending("delivery.heads"))
}

/// `except (Error, OSError, subprocess.TimeoutExpired, ValueError)`.
fn caught(e: &Error) -> bool {
    py::is_error(e)
        || py::raised(e, "OSError")
        || py::raised(e, "TimeoutExpired")
        || py::raised(e, "ValueError")
}

/// The `try` block of `_current`: `None` where it returns "stale".
fn stored(c: &Store, idx: &Value, p: &Value) -> Result<Option<(Value, Value)>, Error> {
    let reference = py::item(idx, "readiness")?;
    let name = reference
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?;
    let raw = c.read_artifact(name)?;
    let data = py::json::loads(&raw).map_err(|e| match e {
        py::json::Loads::Invalid(name) => Error::raised(name),
        py::json::Loads::Unrepresentable => Error::new(FALLBACK, "stored readiness"),
    })?;
    let repositories = py::item(&data, "repositories")?;
    let Value::Object(repositories) = repositories else {
        return Err(Error::raised("AttributeError"));
    };
    let mut pins = Map::new();
    for (name, r) in repositories {
        pins.insert(name.clone(), py::item(r, "revision")?.clone());
    }
    let pins = Value::Object(pins);
    let stale = !py::eq(py::item(&data, "platform")?, &json!(platform(&c.root)?))
        || !py::eq(&pins, py::item(idx, "sources")?)
        || !py::eq(&pins, &delivery_heads(p)?);
    if stale {
        return Ok(None);
    }
    Ok(Some((data, pins)))
}

pub fn current(c: &Store, p: &Value) -> Result<(String, Value), Error> {
    let idx = c
        .get_value("index", py::item(p, "id")?)?
        .unwrap_or(json!({}));
    if !py::truthy(py::get(&idx, "readiness", &Value::Null)?) {
        return Ok(("unknown".into(), json!({})));
    }
    let (data, pins) = match stored(c, &idx, p) {
        Ok(Some(found)) => found,
        Ok(None) => return Ok(("stale".into(), json!({}))),
        Err(e) if caught(&e) => return Ok(("unknown".into(), json!({}))),
        Err(e) => return Err(e),
    };
    let partial = py::truthy(py::item(p, "gaps")?) || !py::truthy(&pins);
    Ok((if partial { "partial" } else { "current" }.into(), data))
}

pub fn summary(state: &str, data: &Value) -> Result<Value, Error> {
    let repos = py::get(data, "repositories", &json!({}))?.clone();
    let Value::Object(listed) = &repos else {
        return Err(Error::raised("AttributeError"));
    };
    let mut states: Vec<Value> = Vec::new();
    for r in listed.values() {
        let x = py::item(r, "state")?;
        py::value::hashable(x)?;
        if !states.iter().any(|y| py::eq(x, y)) {
            states.push(x.clone());
        }
    }
    let has = |name: &str| states.iter().any(|x| py::eq(x, &json!(name)));
    let status = if has("conflict") {
        "conflict"
    } else if has("update") {
        "update"
    } else if states.len() == 1 && has("current") && state == "current" {
        "current"
    } else {
        "unknown"
    };
    Ok(json!({"state": status, "index": state, "repositories": repos}))
}

/// `len(x)`.
fn length(v: &Value) -> Result<usize, Error> {
    match v {
        Value::Array(a) => Ok(a.len()),
        Value::Object(m) => Ok(m.len()),
        Value::String(t) => Ok(py::len(t)),
        _ => Err(Error::raised("TypeError")),
    }
}

pub fn discovery(c: &Store, p: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    let (mut state, data) = current(c, p)?;
    let summary = summary(&state, &data)?;
    let coverage = py::get(&data, "coverage", &json!({}))?.clone();
    if py::truthy(py::get(&coverage, "over_budget", &Value::Null)?)
        || py::truthy(py::get(&coverage, "omitted_locations", &Value::Null)?)
    {
        state = "partial".into();
    }
    let mut pins = Map::new();
    for (name, r) in summary["repositories"].as_object().into_iter().flatten() {
        pins.insert(name.clone(), py::item(r, "revision")?.clone());
    }
    let coverage = py::merge(
        &coverage,
        json!({"unavailable": length(py::item(p, "gaps")?)?, "limits": limits()}),
    );
    let references = py::get(&data, "references", &json!([]))?.clone();
    Ok(json!({
        "state": state, "advisory": true, "embedded": summary, "pins": pins, "coverage": coverage,
        "references": references,
        "limitations": ["Selected committed code and configuration on indexed local mirrors only.",
                        "Lexical matches can include examples or miss dynamic use. Review with the owner.",
                        "No evidence of required permissions, configured credentials or working access."],
    }))
}

pub fn embedded(c: &Store, p: &Value) -> Result<Value, Error> {
    let (state, data) = current(c, p)?;
    let evidence = summary(&state, &data)?;
    let (state, owner, action) = match evidence["state"].as_str() {
        Some("current") => ("ready", "none", ""),
        Some("conflict") => (
            "blocked",
            "agent",
            "Review conflicting managed guidance and verify with embed plan.",
        ),
        Some("update") => (
            "partial",
            "agent",
            "Preview embed plan and propose repository guidance changes.",
        ),
        _ => (
            "unknown",
            "agent",
            "Resolve missing mirrors and refresh the project index.",
        ),
    };
    let reason = format!(
        "embedded_{}",
        evidence["state"].as_str().unwrap_or_default()
    );
    Ok(
        json!([{"state": state, "reason": reason, "next": action, "owner": owner,
                "evidence": evidence}]),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Twin, root, run_python, show};

    /// `observe` over a sequence of blobs, and `start`, compared with Python.
    #[test]
    fn observations_match_python() {
        let mut blobs: Vec<(String, String, Vec<u8>)> = vec![
            (
                "app".into(),
                "src/a.py".into(),
                b"os.environ['X']; os.environ.get('Y'); getenv ( 'Z')".to_vec(),
            ),
            (
                "app".into(),
                "src/b.ts".into(),
                b"process.env.A + import.meta.env['B'] ${HOME} ${lower}".to_vec(),
            ),
            (
                "app".into(),
                "ci.yml".into(),
                b"x: ${{ secrets.TOKEN }}\nsecretKeyRef: y\n".to_vec(),
            ),
            (
                "app".into(),
                "Jenkinsfile".into(),
                b"from_secret: z; secrets [".to_vec(),
            ),
            (
                "app".into(),
                "deploy/Dockerfile".into(),
                b"ENV.fetch( 'A')".to_vec(),
            ),
            (
                "app".into(),
                "README.md".into(),
                b"os.environ['X']".to_vec(),
            ),
            (
                "app".into(),
                "src/token.py".into(),
                b"os.environ['X']".to_vec(),
            ),
            (
                "app".into(),
                "src/Pa\u{17f}sword.py".into(),
                b"os.environ['X']".to_vec(),
            ),
            (
                "app".into(),
                "src/caf\u{e9}.py".into(),
                b"\xe9ENV['A'] \xe9os.environ['B']".to_vec(),
            ),
            (
                "app".into(),
                "src/\u{200b}.py".into(),
                b"os.environ['X']".to_vec(),
            ),
            (
                "app".into(),
                format!("src/{}.py", "x".repeat(240)),
                b"os.environ['X']".to_vec(),
            ),
            (
                "app".into(),
                "src/big.py".into(),
                vec![b'a'; 256 * 1024 + 1],
            ),
            (
                "app".into(),
                "conf.JSON".into(),
                b"{\"a\": \"secrets.X\"}".to_vec(),
            ),
            (
                "app".into(),
                "src/env.go".into(),
                b"os.LookupEnv(\"A\") Getenv(\"B\") env::var(\"C\")".to_vec(),
            ),
        ];
        for i in 0..70 {
            blobs.push((
                "lib".into(),
                format!("pkg/m{i}.rs"),
                b"std::env::var(\"X\")".to_vec(),
            ));
        }
        let script = r#"
import json, sys
sys.path.insert(0, "engine")
import readiness_inventory as r
from pathlib import Path
data = dict(platform="p", repositories={}, references=[], coverage=dict(files=0, bytes=0, skipped=0, over_budget=0, omitted_locations=0))
for repo, path, raw in json.load(sys.stdin):
    r.observe(data, repo, path, bytes.fromhex(raw))
print(json.dumps(data))
print(json.dumps(r.start(Path(sys.argv[1]))))
"#;
        let input = serde_json::to_vec(
            &blobs
                .iter()
                .map(|(r, p, b)| {
                    json!([
                        r,
                        p,
                        b.iter().map(|x| format!("{x:02x}")).collect::<String>()
                    ])
                })
                .collect::<Vec<_>>(),
        )
        .unwrap();
        let here = root();
        let out = String::from_utf8(run_python(
            &["-c", script, here.to_str().unwrap()],
            &input,
            &here,
        ))
        .unwrap();
        let lines: Vec<Value> = out
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        let mut data = json!({"platform": "p", "repositories": {}, "references": [],
            "coverage": {"files": 0, "bytes": 0, "skipped": 0, "over_budget": 0, "omitted_locations": 0}});
        for (repo, path, raw) in &blobs {
            observe(&mut data, repo, path, raw).unwrap();
        }
        assert_eq!(data, lines[0]);
        assert_eq!(start(&root()).unwrap(), lines[1]);
        assert!(data["coverage"]["omitted_locations"].as_i64().unwrap() > 0);
    }

    /// `discovery` and `embedded` on a twin home, for every state reached before `delivery.heads`.
    #[test]
    fn discovery_matches_python() {
        let twin = Twin::new();
        let c = twin.store();
        let put = |kind: &str, id: &str, v: Value| {
            c.put(kind, id, v.as_object().unwrap(), None).unwrap();
        };
        let stale = c
            .blob(br#"{"platform": "old", "repositories": {"app": {"revision": "r1", "state": "current"}}, "coverage": {"over_budget": 1}, "references": [{"repo": "app"}]}"#)
            .unwrap();
        let broken = c.blob(b"not json").unwrap();
        let listed = c.blob(b"[1]").unwrap();
        let bare = c.blob(br#"{"platform": "x"}"#).unwrap();
        let current = c
            .blob(
                format!(
                    r#"{{"platform": "{}", "repositories": {{"app": {{"revision": "r1", "state": "update"}}}}}}"#,
                    platform(&root()).unwrap()
                )
                .as_bytes(),
            )
            .unwrap();
        for (name, index) in [
            ("none", Value::Null),
            ("empty", json!({"sources": {}})),
            (
                "stale",
                json!({"readiness": stale, "sources": {"app": "r1"}}),
            ),
            ("broken", json!({"readiness": broken, "sources": {}})),
            (
                "missing",
                json!({"readiness": "0".repeat(64), "sources": {}}),
            ),
            ("short", json!({"readiness": "abc", "sources": {}})),
            ("listed", json!({"readiness": listed, "sources": {}})),
            ("bare", json!({"readiness": bare, "sources": {}})),
            (
                "moved",
                json!({"readiness": current, "sources": {"app": "r2"}}),
            ),
            ("nosources", json!({"readiness": current})),
            ("numeric", json!({"readiness": 5, "sources": {}})),
        ] {
            put("project", name, json!({"gaps": [], "repos": {}}));
            if !index.is_null() {
                put("index", name, index);
            }
        }
        put("project", "nogaps", json!({"repos": {}}));
        c.commit().unwrap();
        drop(c);
        let names = [
            "none",
            "empty",
            "stale",
            "broken",
            "missing",
            "short",
            "listed",
            "bare",
            "moved",
            "nosources",
            "numeric",
            "nogaps",
        ];
        let code = format!(
            "import readiness_inventory as r\nfor name in {names:?}:\n    c = Context(home, 'r')\n    p = c.need('project', name)\n    show(r.discovery, c, p)\n    c = Context(home, 'r')\n    show(r.embedded, c, p)"
        );
        let python = twin.python(&code);
        for (i, name) in names.iter().enumerate() {
            let c = twin.store();
            let p = c.need("project", name).unwrap();
            assert_eq!(show(discovery(&c, &p)), python[2 * i], "discovery {name}");
            assert_eq!(show(embedded(&c, &p)), python[2 * i + 1], "embedded {name}");
        }
        assert_eq!(python[4]["ok"]["state"], json!("stale"));
    }
}
