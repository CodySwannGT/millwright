//! Port of `engine/code_review.py`: owner-bound code review for agent changes, independent of test
//! success and PR publication. Owns `review.request`, `review.status` and `review.record`;
//! `policy`, `binding`, `status`, `gate` and `confirm` are also called by delivery, work, intent,
//! github_actions, delivery_rollout and readiness_operations.
//!
//! Every operation first checks the candidate with `delivery.guard` and `delivery.validate_source`,
//! and `material` reads pinned sources through `delivery_inputs.source` and `delivery.git`.
//! `delivery.guard` reaches `work.current`, which is not in Rust yet (`pending`), so Rust answers
//! only the argument and candidate checks before it. `policy`, `binding`, `gate` and `status` serve
//! their callers wherever no material is read.

use super::Owner;
use super::capabilities;
use super::delivery_checks::{PRIVATE, SECRET};
use super::review_protocol::{EFFORTS, OPERATION, packet, validate};
use crate::py;
use crate::pylib::printable::isprintable;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, require, safe};
use serde_json::{Map, Value, json};
use std::collections::{BTreeSet, HashSet};

pub const OWNER: Owner = Owner {
    module: "code_review",
    ops: &["review.request", "review.status", "review.record"],
    calls: &[],
    handle,
};

const POLICY_ERROR: &str = "invalid_code_review_policy";

fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::value::getitem(d, key)
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `core.safe(value)` for any JSON value: only strings can be IDs.
fn safe_value(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `policy(settings)`: the project's code review rule, or None when it has none.
pub fn policy(settings: &Value) -> Result<Value, Error> {
    if !py::within(settings, &json!("code_review"))? {
        return Ok(Value::Null);
    }
    let rule = item(settings, "code_review")?;
    let shape = match rule {
        Value::Object(m) => {
            m.len() == 2
                && m.contains_key("providers")
                && m.contains_key("effort")
                && EFFORTS.iter().any(|e| py::eq(&m["effort"], &json!(e)))
                && m["providers"]
                    .as_array()
                    .is_some_and(|p| (1..=16).contains(&p.len()))
        }
        _ => false,
    };
    require(shape, POLICY_ERROR, "")?;
    let providers = rule["providers"].as_array().unwrap();
    let mut seen: Vec<&str> = Vec::new();
    let mut named = true;
    for k in providers {
        match k {
            Value::String(s) => {
                safe(s)?;
                seen.push(s);
            }
            _ => {
                named = false;
                break;
            }
        }
    }
    let distinct = named && {
        let mut unique = seen.clone();
        unique.sort_unstable();
        unique.dedup();
        unique.len() == providers.len()
    };
    require(distinct, POLICY_ERROR, "")?;
    // Older controllers must see a missing required executor and refuse the candidate.
    let required = py::get(settings, "required", &Value::Null)?;
    let counted = match required {
        Value::Array(r) => r.iter().filter(|x| py::eq(x, &json!(OPERATION))).count() == 1,
        _ => false,
    };
    let mut clash = false;
    if counted {
        'fields: for field in ["checks", "remote_checks"] {
            let empty = json!([]);
            for cmd in py::iterate(py::get(settings, field, &empty)?)? {
                if py::eq(py::value::getitem(&cmd, "id")?, &json!(OPERATION)) {
                    clash = true;
                    break 'fields;
                }
            }
        }
    }
    require(counted && !clash, POLICY_ERROR, "")?;
    Ok(rule.clone())
}

/// `binding(c, project)`: the first gateway-bound reviewer among the policy's providers.
pub fn binding(c: &Store, project: &Value) -> Result<Value, Error> {
    let rule = policy(item(project, "policy")?)?;
    if rule.is_null() {
        // `None["providers"]`.
        return Err(Error::raised("TypeError"));
    }
    for provider in py::iterate(item(&rule, "providers")?)? {
        let key = capabilities::key(item(project, "id")?, &json!(OPERATION), &provider)?;
        if let Some(found) = c.get("capability", &key)?
            && py::truthy(&found)
            && item(item(&found, "source")?, "kind")? == &json!("gateway")
        {
            return Ok(found);
        }
    }
    Ok(Value::Null)
}

/// `text(content)`: reviewable UTF-8 text without NUL bytes or recognizable secrets.
pub fn text(content: &[u8]) -> Result<String, Error> {
    require(
        !content.contains(&0) && !SECRET.is_match(content),
        "unsupported_review_input",
        "",
    )?;
    std::str::from_utf8(content)
        .map(str::to_string)
        .map_err(|_| Error::new("unsupported_review_input", ""))
}

/// `str(PurePosixPath(path).parents[i])` for each parent that has parts (not ".").
fn parents(path: &str) -> Vec<String> {
    let (root, rest) = if path.starts_with("//") && !path.starts_with("///") {
        ("//", &path[2..])
    } else if path.starts_with('/') {
        ("/", path.trim_start_matches('/'))
    } else {
        ("", path)
    };
    let parts: Vec<&str> = rest
        .split('/')
        .filter(|p| !p.is_empty() && *p != ".")
        .collect();
    let mut out = Vec::new();
    for n in (0..parts.len()).rev() {
        if n == 0 && root.is_empty() {
            break;
        }
        out.push(format!("{root}{}", parts[..n].join("/")));
    }
    out
}

/// `str(parent / name)`.
fn joined(parent: &str, name: &str) -> String {
    if parent.ends_with('/') {
        format!("{parent}{name}")
    } else {
        format!("{parent}/{name}")
    }
}

/// Pinned file bytes by `repo/path`: (path, mode, bytes), as `delivery_inputs.source` returns them.
type Files = Vec<(String, i64, Vec<u8>)>;

/// `delivery_inputs.source(project, pins, delivery.git, include=include)`.
fn delivery_inputs_source(
    project: &Value,
    pins: &Value,
    include: &BTreeSet<String>,
) -> Result<Files, Error> {
    let include: HashSet<String> = include.iter().cloned().collect();
    let mut git =
        |root: &Value, args: &[Value], data: Option<&[u8]>| delivery_git(root, args, data);
    super::delivery_inputs::source(project, pins, &mut git, Some(&include))
}

/// `delivery.git(root, *args, binary=True, data=data)`.
fn delivery_git(root: &Value, args: &[Value], data: Option<&[u8]>) -> Result<Vec<u8>, Error> {
    super::delivery::git_fn(root, args, data)
}

/// `delivery.guard(c, ticket, attempt)`.
fn delivery_guard(c: &mut Store, ticket: &Value, attempt: &Value) -> Result<Value, Error> {
    super::delivery::guard(c, ticket, attempt)
}

/// `delivery.validate_source(c, cand, t, project)`.
fn delivery_validate_source(
    c: &mut Store,
    cand: &Value,
    t: &Value,
    project: &Value,
) -> Result<(), Error> {
    super::delivery::validate_source(c, cand, t, project)
}

fn lookup<'a>(files: &'a Files, key: &str) -> Option<&'a Vec<u8>> {
    files.iter().find(|f| f.0 == key).map(|f| &f.2)
}

/// `material(project, bases, pins, changed)`: base rules and diffs read from immutable objects,
/// with the source reader's exclusions for both sides.
pub fn material(
    project: &Value,
    bases: &Value,
    pins: &Value,
    changed: &Value,
) -> Result<(Value, Value), Error> {
    let Value::Object(changed_map) = changed else {
        return Err(Error::raised("AttributeError"));
    };
    let mut paths: BTreeSet<String> = BTreeSet::new();
    for (repo, names) in changed_map {
        for name in py::iterate(names)? {
            match name {
                Value::String(n) => {
                    paths.insert(format!("{repo}/{n}"));
                }
                _ => return Err(Error::raised("TypeError")),
            }
        }
    }
    require(
        !paths.is_empty() && paths.len() <= 256,
        "review_size_limit",
        "",
    )?;
    let mut rules: BTreeSet<String> = BTreeSet::new();
    for path in &paths {
        require(
            isprintable(path) && !PRIVATE.is_match(path),
            "unsupported_review_input",
            "",
        )?;
        for parent in parents(path) {
            for name in ["AGENTS.md", "CLAUDE.md"] {
                rules.insert(joined(&parent, name));
            }
        }
    }
    let include: BTreeSet<String> = paths.union(&rules).cloned().collect();
    let before = delivery_inputs_source(project, bases, &include)?;
    let after = delivery_inputs_source(project, pins, &paths)?;
    let total: usize = before.iter().chain(&after).map(|f| f.2.len()).sum();
    require(total <= 8 << 20, "review_size_limit", "")?;
    for f in before.iter().chain(&after) {
        text(&f.2)?;
    }
    let mut diffs = Map::new();
    let Value::Object(mirrors) = item(project, "mirrors")? else {
        return Err(Error::raised("AttributeError"));
    };
    for (repo, root) in mirrors {
        let (base, pin) = (
            py::value::getitem(bases, repo)?,
            py::value::getitem(pins, repo)?,
        );
        if py::eq(base, pin) {
            require(!changed_map.contains_key(repo), "review_scope", "")?;
            continue;
        }
        let args = [
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--no-color",
        ]
        .map(|a| json!(a));
        let mut names_args = args.to_vec();
        names_args.extend([
            json!("--name-only"),
            json!("-z"),
            base.clone(),
            pin.clone(),
            json!("--"),
        ]);
        let observed = delivery_git(root, &names_args, None)?;
        require(observed.ends_with(b"\0"), "review_scope", "")?;
        let parts: Vec<&[u8]> = observed.split(|b| *b == 0).collect();
        let mut names = Vec::new();
        for name in &parts[..parts.len() - 1] {
            names.push(text(name)?);
        }
        let mut expected: Vec<Value> = match changed_map.get(repo) {
            Some(v) => py::iterate(v)?,
            None => Vec::new(),
        };
        py::sort_by_key(&mut expected, Value::clone);
        let mut sorted_names: Vec<Value> = names.iter().map(|n| json!(n)).collect();
        py::sort_by_key(&mut sorted_names, Value::clone);
        require(
            !names.is_empty() && sorted_names == expected,
            "review_scope",
            "",
        )?;
        for name in &names {
            let path = format!("{repo}/{name}");
            require(
                lookup(&before, &path).is_some() || lookup(&after, &path).is_some(),
                "review_scope",
                "",
            )?;
            let mut diff_args = args.to_vec();
            diff_args.extend([
                json!("--text"),
                json!("--full-index"),
                base.clone(),
                pin.clone(),
                json!("--"),
                json!(format!(":(literal){name}")),
            ]);
            let raw = delivery_git(root, &diff_args, None)?;
            require(!raw.is_empty(), "review_scope", "")?;
            diffs.insert(path, json!(text(&raw)?));
        }
    }
    let keys: BTreeSet<String> = diffs.keys().cloned().collect();
    require(keys == paths, "review_scope", "")?;
    let mut base_rules = Map::new();
    for key in &rules {
        if let Some(raw) = lookup(&before, key) {
            base_rules.insert(key.clone(), json!(text(raw)?));
        }
    }
    Ok((Value::Object(base_rules), Value::Object(diffs)))
}

/// `request(c, project, cand, selected)`: the review packet for this candidate and reviewer.
pub fn request(c: &Store, project: &Value, cand: &Value, selected: &Value) -> Result<Value, Error> {
    let policy = item(project, "policy")?;
    let mut scope = Map::new();
    scope.insert("purpose".into(), json!("millwright-code-review-v1"));
    scope.insert("instance".into(), json!(c.instance));
    scope.insert("project".into(), item(project, "id")?.clone());
    for k in ["ticket", "attempt"] {
        scope.insert(k.into(), item(cand, k)?.clone());
    }
    scope.insert("candidate".into(), item(cand, "id")?.clone());
    for k in ["bases", "pins"] {
        scope.insert(k.into(), item(cand, k)?.clone());
    }
    scope.insert("policy".into(), json!(hash(policy)?));
    scope.insert("binding".into(), item(selected, "nonce")?.clone());
    scope.insert(
        "subject".into(),
        item(item(selected, "source")?, "subject")?.clone(),
    );
    scope.insert("provider".into(), item(selected, "environment")?.clone());
    scope.insert(
        "effort".into(),
        item(item(policy, "code_review")?, "effort")?.clone(),
    );
    let (rules, diffs) = material(
        project,
        item(cand, "bases")?,
        item(cand, "pins")?,
        item(cand, "changed")?,
    )?;
    packet(&Value::Object(scope), &rules, &diffs)
}

/// `status(c, project, cand)`: None when no review applies, else the review's state.
pub fn status(c: &Store, project: &Value, cand: &Value) -> Result<Value, Error> {
    if !py::truthy(item(cand, "changed")?) || !py::truthy(&policy(item(project, "policy")?)?) {
        return Ok(Value::Null);
    }
    if let Some(rejection) = py::context_get(c, "review_rejection", item(cand, "id")?)?
        && py::truthy(&rejection)
    {
        // Replacing an unavailable provider must never wash away a received finding.
        return Ok(item(&rejection, "decision")?.clone());
    }
    let selected = binding(c, project)?;
    if !py::truthy(&selected) {
        return Ok(json!({"state": "unavailable", "candidate": item(cand, "id")?}));
    }
    let bundle = request(c, project, cand, &selected)?;
    let mut info = Map::new();
    info.insert("candidate".into(), item(cand, "id")?.clone());
    info.insert("provider".into(), item(&selected, "environment")?.clone());
    info.insert("request".into(), item(&bundle, "request")?.clone());
    info.insert(
        "effort".into(),
        item(item(&bundle, "scope")?, "effort")?.clone(),
    );
    info.insert("binding".into(), item(&selected, "nonce")?.clone());
    let row = py::context_get(c, "code_review", item(&bundle, "request")?)?;
    let Some(row) = row.filter(py::truthy) else {
        info.insert("state".into(), json!("waiting"));
        return Ok(Value::Object(info));
    };
    let data = item(&row, "data")?;
    validate(&bundle, data)?;
    capabilities::verify_signature(&selected, data, item(&row, "signature")?)?;
    info.insert("state".into(), item(data, "verdict")?.clone());
    info.insert("receipt".into(), item(&row, "id")?.clone());
    info.insert("evidence".into(), json!(hash(data)?));
    Ok(Value::Object(info))
}

/// `gate(c, project, cand)`: `{}` when no review applies, else the approved review.
pub fn gate(c: &Store, project: &Value, cand: &Value) -> Result<Value, Error> {
    let result = status(c, project, cand)?;
    if result.is_null() {
        return Ok(json!({}));
    }
    let state = item(&result, "state")?;
    // `Error(code, message)` reads `message or code`.
    let message = if py::truthy(state) {
        py::str(state)
    } else {
        String::new()
    };
    require(
        state == &json!("approved"),
        "code_review_required",
        &message,
    )?;
    Ok(json!({"code_review": result}))
}

/// `confirm(c, project, pr)`: between component updates the writer lock can admit a policy or
/// gateway change.
pub fn confirm(c: &Store, project: &Value, pr: &Value) -> Result<(), Error> {
    let fresh = c.need_value("project", item(project, "id")?)?;
    let in_pr = py::within(pr, &json!("code_review"))?;
    if in_pr || py::within(item(&fresh, "policy")?, &json!("code_review"))? {
        require(
            py::eq(item(&fresh, "rev")?, item(project, "rev")?) && in_pr,
            "review_changed",
            "",
        )?;
        let selected = binding(c, &fresh)?;
        let ok = py::truthy(&selected)
            && py::eq(
                item(&selected, "nonce")?,
                item(item(pr, "code_review")?, "binding")?,
            );
        require(ok, "review_changed", "")?;
    }
    Ok(())
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == c.actor && c.actor == "owner", "denied", "")?;
    let fields: &[&str] = if op == "review.record" {
        &["candidate", "data", "signature"]
    } else {
        &["candidate"]
    };
    let names = a
        .as_object()
        .map(|m| m.keys().map(String::as_str).collect::<BTreeSet<_>>());
    require(
        names == Some(fields.iter().copied().collect()),
        "invalid_code_review",
        "",
    )?;
    let cand = c.need("candidate", &safe_value(&a["candidate"])?)?;
    let t = delivery_guard(c, item(&cand, "ticket")?, item(&cand, "attempt")?)?;
    let project = c.need_value("project", item(&t, "project")?)?;
    let configured = py::eq(item(&cand, "project")?, item(&project, "id")?)
        && py::truthy(item(&cand, "changed")?)
        && py::truthy(&policy(item(&project, "policy")?)?);
    require(configured, "review_not_configured", "")?;
    delivery_validate_source(c, &cand, &t, &project)?;
    if op == "review.status" {
        return status(c, &project, &cand);
    }
    if let Some(rejection) = py::context_get(c, "review_rejection", item(&cand, "id")?)?
        && py::truthy(&rejection)
    {
        let receipt = item(item(&rejection, "decision")?, "receipt")?;
        let prior = c.need_value("code_review", receipt)?;
        let same = op == "review.record"
            && py::eq(item(&prior, "data")?, &a["data"])
            && py::eq(item(&prior, "signature")?, &a["signature"]);
        require(same, "review_conflict", "")?;
        return Ok(prior);
    }
    let selected = binding(c, &project)?;
    require(py::truthy(&selected), "review_unavailable", "")?;
    let bundle = request(c, &project, &cand, &selected)?;
    if op == "review.request" {
        return Ok(bundle);
    }
    require(op == "review.record", "unknown_operation", "")?;
    let data = &a["data"];
    validate(&bundle, data)?;
    capabilities::verify_signature(&selected, data, &a["signature"])?;
    let key = match item(&bundle, "request")? {
        Value::String(s) => s.clone(),
        _ => return Err(Error::new(FALLBACK, "non-text request digest")),
    };
    if let Some(prior) = c.get("code_review", &key)?
        && py::truthy(&prior)
    {
        require(py::eq(item(&prior, "data")?, data), "review_conflict", "")?;
        return Ok(prior);
    }
    let mut row = Map::new();
    row.insert("project".into(), item(&project, "id")?.clone());
    row.insert("candidate".into(), item(&cand, "id")?.clone());
    row.insert("scope".into(), item(&bundle, "scope")?.clone());
    row.insert("data".into(), data.clone());
    row.insert("signature".into(), a["signature"].clone());
    let saved = c.put("code_review", &key, &row, Some(0))?;
    if item(data, "verdict")? == &json!("changes_requested") {
        let decision = status(c, &project, &cand)?;
        let id = match item(&cand, "id")? {
            Value::String(s) => s.clone(),
            _ => return Err(Error::new(FALLBACK, "non-text candidate id")),
        };
        let mut rejection = Map::new();
        rejection.insert("decision".into(), decision);
        c.put("review_rejection", &id, &rejection, Some(0))?;
    }
    Ok(saved)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parents_match_pure_posix_path() {
        // [str(p) for p in PurePosixPath(path).parents if p.parts], from Python 3.14.
        for (path, want) in [
            ("repo/a/b.py", vec!["repo/a", "repo"]),
            ("repo/b.py", vec!["repo"]),
            ("repo//a/./b", vec!["repo/a", "repo"]),
            ("/x", vec!["/"]),
            ("//x/y", vec!["//x", "//"]),
            ("///x/y", vec!["/x", "/"]),
            ("repo/a/", vec!["repo"]),
            ("./repo/a", vec!["repo"]),
            ("repo/../b", vec!["repo/..", "repo"]),
        ] {
            assert_eq!(parents(path), want, "{path}");
        }
        assert_eq!(joined("/", "AGENTS.md"), "/AGENTS.md");
        assert_eq!(joined("//", "AGENTS.md"), "//AGENTS.md");
        assert_eq!(joined("repo/a", "CLAUDE.md"), "repo/a/CLAUDE.md");
    }

    #[test]
    fn text_refuses_nul_secrets_and_invalid_utf8() {
        assert_eq!(text(b"ok\n").unwrap(), "ok\n");
        for bad in [
            &b"a\0b"[..],
            b"\xff",
            // Split so this source holds no secret a delivery check would refuse.
            concat!("key AKIA", "ABCDEFGHIJKLMNOP").as_bytes(),
            concat!("-----BEGIN ", "PRIVATE KEY-----").as_bytes(),
        ] {
            assert_eq!(text(bad).unwrap_err().code, "unsupported_review_input");
        }
    }
}
