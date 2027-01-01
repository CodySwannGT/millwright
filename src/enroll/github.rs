//! `scripts/enroll_github.py`: read GitHub.com metadata through the operator's own `gh`, or
//! explicitly propose and approve one private repository.

use super::{Fail, R, effect, exact_reply, is_int, valid};
use crate::ci::{self, encode, lock, private, same, save, sha};
use mw_engine::pylib::json as pyjson;
use serde_json::{Map, Value, json};
use std::os::fd::AsRawFd;
use std::path::Path;
use std::process::Command;
use std::time::Duration;

pub(crate) const LOGIN: &str = r"[A-Za-z0-9](?:[A-Za-z0-9_-]{0,37}[A-Za-z0-9])?";
const BRANCH: &str = r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}";

fn require(ok: bool, reason: &str) -> R<()> {
    super::require(ok, reason)
}

/// `d.get(key)`: `None` as JSON null, as Python's `None`.
fn get<'a>(d: &'a Value, key: &str) -> &'a Value {
    d.get(key).unwrap_or(&Value::Null)
}

fn truthy(v: &Value) -> bool {
    mw_engine::py::truthy(v)
}

fn text(v: &Value) -> Option<&str> {
    v.as_str()
}

/// `_parts(repo)`: the owner and name of `OWNER/NAME`.
fn parts(repo: &Value) -> R<(String, String)> {
    let Some(repo) = repo.as_str().filter(|r| r.matches('/').count() == 1) else {
        return Err(Fail::Invalid("invalid_github_repository".into()));
    };
    let (owner, name) = repo.split_once('/').unwrap();
    let lower = name.to_lowercase();
    require(
        valid(LOGIN, owner)
            && valid(r"[A-Za-z0-9_.-]{1,100}", name)
            && !lower.ends_with(".git")
            && !lower.ends_with('.'),
        "invalid_github_repository",
    )?;
    Ok((owner.to_string(), name.to_string()))
}

pub(crate) fn check(repo: &str) -> R<()> {
    parts(&json!(repo)).map(|_| ())
}

/// `str.splitlines()` on text decoded as Latin-1.
fn splitlines(t: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0;
    let b: Vec<(usize, char)> = t.char_indices().collect();
    let mut i = 0;
    while i < b.len() {
        let (at, c) = b[i];
        if matches!(
            c,
            '\n' | '\r' | '\x0b' | '\x0c' | '\x1c' | '\x1d' | '\x1e' | '\u{85}'
        ) {
            out.push(&t[start..at]);
            let mut next = at + c.len_utf8();
            if c == '\r' && b.get(i + 1).is_some_and(|&(_, d)| d == '\n') {
                next += 1;
                i += 1;
            }
            start = next;
        }
        i += 1;
    }
    if start < t.len() {
        out.push(&t[start..]);
    }
    out
}

/// Python's `str.isspace()` for a Latin-1 character.
fn space(c: char) -> bool {
    matches!(c, '\t'..='\r' | '\x1c'..='\x1f' | ' ' | '\u{85}' | '\u{a0}')
}

/// `_api(endpoint, body=..., absent=..., shape=...)`: the reply and its headers, or `None` for an
/// expected absence. `list` is `shape=list`.
fn api(
    endpoint: &str,
    body: Option<&Value>,
    absent: bool,
    list: bool,
) -> R<(Option<Value>, Map<String, Value>)> {
    let unavailable = || Fail::Invalid("github_cli_or_response_unavailable".into());
    let mut cmd = Command::new("gh");
    cmd.args([
        "api",
        "--hostname",
        "github.com",
        "--include",
        "--method",
        if body.is_none() { "GET" } else { "POST" },
        "-H",
        "Accept: application/vnd.github+json",
        endpoint,
    ]);
    if body.is_some() {
        cmd.args(["--input", "-"]);
    }
    cmd.envs([
        ("GH_HOST", "github.com"),
        ("GH_PROMPT_DISABLED", "1"),
        ("GH_NO_UPDATE_NOTIFIER", "1"),
        ("GH_DEBUG", ""),
        ("GH_FORCE_TTY", ""),
        ("NO_COLOR", "1"),
    ])
    .current_dir("/");
    let input = body.map(encode).unwrap_or_default();
    let (code, stdout) =
        ci::run(cmd, Some(input), Duration::from_secs(30)).ok_or_else(unavailable)?;
    let mut flat = Vec::with_capacity(stdout.len());
    let mut i = 0;
    while i < stdout.len() {
        if stdout[i] == b'\r' && stdout.get(i + 1) == Some(&b'\n') {
            i += 1;
            continue;
        }
        flat.push(stdout[i]);
        i += 1;
    }
    let at = flat
        .windows(2)
        .position(|w| w == b"\n\n")
        .ok_or_else(unavailable)?;
    let (heads, raw) = (&flat[..at], &flat[at + 2..]);
    let heads: String = heads.iter().map(|&b| char::from(b)).collect();
    let mut lines = splitlines(&heads).into_iter();
    let first = lines.next().ok_or_else(unavailable)?;
    let words: Vec<&str> = first.split(space).filter(|w| !w.is_empty()).collect();
    let status = words
        .get(1)
        .and_then(|w| crate::argparse::py_int(w))
        .ok_or_else(unavailable)?;
    let mut headers = Map::new();
    for line in lines {
        let (k, v) = line.split_once(':').ok_or_else(unavailable)?;
        headers.insert(k.to_lowercase(), json!(v.trim_matches(space)));
    }
    let decoded = pyjson::decode(raw).map_err(|_| unavailable())?;
    if decoded.surrogates {
        return Err(exact_reply("github_json_surrogate", unavailable()));
    }
    let tree =
        pyjson::loads(&decoded.text, pyjson::Options::default()).map_err(|_| unavailable())?;
    if ci::repeats(&tree) {
        return Err(unavailable());
    }
    let data = crate::pyj::exact(&tree)
        .ok_or_else(|| exact_reply("github_json_inexact", unavailable()))?;
    let shaped = if list {
        data.is_array()
    } else {
        data.is_object()
    };
    require(
        shaped && !headers.contains_key("x-github-sso"),
        "github_access_unverified",
    )?;
    if status == 404
        && absent
        && code == Some(1)
        && same(get(&data, "message"), &json!("Not Found"))
    {
        return Ok((None, headers));
    }
    let wanted = if body.is_none() { 200 } else { 201 };
    require(
        code == Some(0) && status == wanted,
        if status == 404 {
            "github_repository_missing_or_inaccessible"
        } else {
            "github_request_failed"
        },
    )?;
    Ok((Some(data), headers))
}

fn api_get(endpoint: &str) -> R<(Value, Map<String, Value>)> {
    let (data, headers) = api(endpoint, None, false, false)?;
    Ok((data.unwrap_or(Value::Null), headers))
}

/// `_id(row)`: a positive int.
fn id(row: &Value) -> R<Value> {
    let v = get(row, "id");
    require(
        is_int(v) && (v.as_u64().is_some_and(|n| n > 0)),
        "github_identity_unverified",
    )?;
    Ok(v.clone())
}

fn branch_ok(branch: &Value) -> bool {
    branch.as_str().is_some_and(|b| {
        valid(BRANCH, b)
            && !b.ends_with('/')
            && !b.ends_with('.')
            && !b.ends_with(".lock")
            && !b.contains("//")
            && !b.contains("/.")
    })
}

/// `_metadata(repo, row, owner_id)`.
fn metadata(repo: &str, row: &Value, owner_id: Option<&Value>) -> R<Value> {
    let full = get(row, "full_name");
    let (canonical, name) = parts(full)?;
    let full = full.as_str().unwrap().to_string();
    let account = get(row, "owner");
    require(
        full.to_lowercase() == repo.to_lowercase()
            && same(get(row, "name"), &json!(name))
            && account.is_object()
            && same(get(account, "login"), &json!(canonical)),
        "github_repository_changed",
    )?;
    let actual_owner = id(account)?;
    require(
        owner_id.is_none_or(|o| same(&actual_owner, o)),
        "github_repository_changed",
    )?;
    require(
        get(row, "archived") == &Value::Bool(false)
            && get(row, "disabled") == &Value::Bool(false)
            && !truthy(get(account, "suspended_at"))
            && !truthy(get(account, "disabled")),
        "github_repository_inactive",
    )?;
    let (branch, hidden) = (get(row, "default_branch"), get(row, "private"));
    require(branch_ok(branch), "invalid_github_default_branch")?;
    require(
        hidden.is_boolean()
            && owner_id.is_none_or(|_| {
                hidden == &Value::Bool(true) && same(get(row, "visibility"), &json!("private"))
            }),
        "github_private_repository_required",
    )?;
    let mut out = Map::new();
    out.insert("repo".into(), json!(full));
    out.insert("id".into(), id(row)?);
    out.insert("branch".into(), branch.clone());
    out.insert("private".into(), hidden.clone());
    out.insert(
        "url".into(),
        json!(format!("https://github.com/{full}.git")),
    );
    Ok(Value::Object(out))
}

/// `resolve(repo)`: no proposal, creation or administrative permission implied by this lookup.
pub(crate) fn resolve(repo: &str) -> R<Value> {
    check(repo)?;
    let (row, _) = api_get(&format!("repos/{repo}"))?;
    metadata(repo, &row, None)
}

/// `people(repo)`: the account IDs that can open a repository, `None` when the list may be longer
/// than one page.
pub(crate) fn people(repo: &Value) -> R<Option<Vec<Value>>> {
    parts(repo)?;
    let repo = repo.as_str().unwrap();
    let (rows, _) = api(
        &format!("repos/{repo}/collaborators?affiliation=all&per_page=100"),
        None,
        false,
        true,
    )?;
    let rows = rows.unwrap_or(Value::Null);
    let rows = rows.as_array().map(Vec::as_slice).unwrap_or_default();
    require(
        rows.iter().all(Value::is_object),
        "github_access_unverified",
    )?;
    if rows.len() >= 100 {
        return Ok(None);
    }
    let mut ids: Vec<Value> = Vec::new();
    for row in rows {
        let v = id(row)?;
        if !ids.iter().any(|x| same(x, &v)) {
            ids.push(v);
        }
    }
    Ok(Some(ids))
}

/// `_pages(endpoint)`: at most two pages of 100, never a supplied URL.
fn pages(endpoint: &str) -> R<Vec<Value>> {
    let mut result = Vec::new();
    for page in [1, 2] {
        let (rows, headers) = api(
            &format!("{endpoint}?per_page=100&page={page}"),
            None,
            false,
            true,
        )?;
        let rows = match rows {
            Some(Value::Array(rows)) => rows,
            _ => Vec::new(),
        };
        require(
            rows.len() <= 100 && rows.iter().all(Value::is_object),
            "github_inventory_unconfirmed",
        )?;
        result.extend(rows);
        let link = headers.get("link").and_then(Value::as_str).unwrap_or("");
        if !link.contains("rel=\"next\"") {
            return Ok(result);
        }
    }
    Err(Fail::Invalid("github_inventory_too_large".into()))
}

/// `urllib.parse.quote(name, safe="")`.
fn quote(name: &str) -> String {
    let mut out = String::new();
    for b in name.bytes() {
        if b.is_ascii_alphanumeric() || b"_.-~".contains(&b) {
            out.push(char::from(b));
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

/// `branch_rules(repo)`: only visible branch rules. No Git checkout, enrollment, or write.
pub(crate) fn branch_rules(repo: &str) -> R<Value> {
    let identity = resolve(repo)?;
    let full = identity["repo"].as_str().unwrap_or_default().to_string();
    let base = format!("repos/{full}");
    let mut branches = Map::new();
    let mut pins = Map::new();
    let initial = pages(&format!("{base}/branches"))?;
    for row in &initial {
        let name = get(row, "name");
        let commit = get(row, "commit");
        let protected = get(row, "protected");
        let named = name.as_str().filter(|n| {
            valid(BRANCH, n)
                && n.split('/').all(|x| !matches!(x, "" | "." | ".."))
                && !branches.contains_key(*n)
        });
        let Some(name) = named.filter(|_| {
            protected.is_boolean()
                && commit.is_object()
                && get(commit, "sha")
                    .as_str()
                    .is_some_and(|s| valid("[a-f0-9]{40}|[a-f0-9]{64}", s))
        }) else {
            return Err(Fail::Invalid("github_inventory_unconfirmed".into()));
        };
        pins.insert(name.to_string(), commit["sha"].clone());
        let reference = quote(name);
        let mut active = pages(&format!("{base}/rules/branches/{reference}"))?;
        require(
            active
                .iter()
                .all(|r| get(r, "type").as_str().is_some_and(|t| valid("[a-z_]+", t))),
            "github_inventory_unconfirmed",
        )?;
        let mut classic = Value::Null;
        if protected == &Value::Bool(true) {
            // A ruleset can protect a branch without a classic rule. Missing protection data may
            // also reflect access. Do not guess which.
            let (found, _) = api_get(&format!("{base}/branches/{reference}/protection"))?;
            require(
                truthy(get(&found, "url"))
                    && [
                        "required_status_checks",
                        "required_pull_request_reviews",
                        "enforce_admins",
                        "restrictions",
                        "required_linear_history",
                    ]
                    .iter()
                    .any(|k| found.get(*k).is_some()),
                "github_inventory_unconfirmed",
            )?;
            classic = found;
        }
        active.sort_by_key(encode);
        let evidence = json!([
            identity["id"],
            name,
            protected,
            get(row, "protection"),
            active,
            classic
        ]);
        branches.insert(
            name.to_string(),
            json!({"protected": protected, "rules": sha(&encode(&evidence))}),
        );
    }
    let default = identity["branch"].as_str().unwrap_or_default();
    require(
        branches.contains_key(default)
            && same(&resolve(repo)?, &identity)
            && same(
                &Value::Array(pages(&format!("{base}/branches"))?),
                &Value::Array(initial),
            ),
        "github_inventory_changed",
    )?;
    Ok(json!({
        "repository": identity["id"],
        "heads": pins,
        "rules": {"default": identity["branch"], "branches": branches},
    }))
}

/// `_actor()`: the signed-in user's login and ID, with the `repo` scope.
fn actor() -> R<(Value, Value)> {
    let (actor, headers) = api_get("user")?;
    require(
        get(&actor, "login")
            .as_str()
            .is_some_and(|l| valid(LOGIN, l))
            && same(get(&actor, "type"), &json!("User"))
            && !truthy(get(&actor, "suspended_at"))
            && !truthy(get(&actor, "disabled")),
        "github_actor_unverified",
    )?;
    let scopes = headers
        .get("x-oauth-scopes")
        .and_then(Value::as_str)
        .unwrap_or("");
    require(
        scopes
            .split(',')
            .any(|s| s.trim_matches(|c: char| c.is_whitespace()) == "repo"),
        "github_private_visibility_unverified_use_existing_repo",
    )?;
    Ok((actor["login"].clone(), id(&actor)?))
}

fn same_actor(p: &Value) -> R<bool> {
    let (login, number) = actor()?;
    let at = |k: &str| p.get(k).ok_or(Fail::Other);
    Ok(same(&login, at("actor")?) && same(&number, at("actor_id")?))
}

/// `_proposal(repo, auto_init)`.
fn proposal(repo: &str, auto_init: bool) -> R<Value> {
    let (owner, name) = parts(&json!(repo))?;
    let (login, actor_id) = actor()?;
    let login_text = text(&login).unwrap_or_default().to_string();
    let (owner, owner_id, endpoint) = if owner.to_lowercase() == login_text.to_lowercase() {
        (
            login_text.clone(),
            actor_id.clone(),
            "user/repos".to_string(),
        )
    } else {
        let (membership, _) = api_get(&format!("user/memberships/orgs/{owner}"))?;
        let org = get(&membership, "organization");
        require(
            same(get(&membership, "state"), &json!("active"))
                && same(get(&membership, "role"), &json!("admin"))
                && org.is_object()
                && get(org, "login")
                    .as_str()
                    .is_some_and(|l| valid(LOGIN, l) && l.to_lowercase() == owner.to_lowercase()),
            "github_org_owner_required",
        )?;
        let owner = org["login"].as_str().unwrap().to_string();
        let owner_id = id(org)?;
        let (info, _) = api_get(&format!("orgs/{owner}"))?;
        let owned = get(&info, "owned_private_repos");
        require(
            same(get(&info, "login"), &json!(owner))
                && same(&id(&info)?, &owner_id)
                && !truthy(get(&info, "suspended_at"))
                && !truthy(get(&info, "disabled"))
                && is_int(owned),
            "github_organization_visibility_unverified",
        )?;
        let endpoint = format!("orgs/{owner}/repos");
        (owner, owner_id, endpoint)
    };
    let canonical = format!("{owner}/{name}");
    // GitHub masks inaccessible private repos with 404. Require owner visibility first.
    let (found, _) = api(&format!("repos/{canonical}"), None, true, false)?;
    require(found.is_none(), "github_repository_exists")?;
    let mut p = Map::new();
    p.insert("action".into(), json!("create_private_repository"));
    p.insert("host".into(), json!("github.com"));
    p.insert("actor".into(), login);
    p.insert("actor_id".into(), actor_id);
    p.insert("owner".into(), json!(owner));
    p.insert("owner_id".into(), owner_id);
    p.insert("repo".into(), json!(canonical));
    p.insert("endpoint".into(), json!(endpoint));
    p.insert("absent".into(), json!(true));
    p.insert("private".into(), json!(true));
    p.insert("auto_init".into(), json!(auto_init));
    let digest = sha(&encode(&Value::Object(p.clone())));
    p.insert("plan_sha256".into(), json!(digest));
    Ok(Value::Object(p))
}

/// `create(path, repo, requested=True, approve=...)`: persist intent before the POST. A lost
/// creation response never licenses adoption by name.
pub(crate) fn create(path: &Path, repo: &str, approve: Option<&str>) -> R<Value> {
    let auto_init = true;
    check(repo)?;
    private(path)?;
    let folder = path.join(".github-enroll");
    ci::mkdir(&folder, 0o700, false)?;
    private(&folder)?;
    let receipt = folder.join(format!("{}.json", sha(repo.to_lowercase().as_bytes())));
    let fd = lock(&folder)?;
    let persist = |data: &Value| -> R<()> {
        effect();
        save(&receipt, &encode(data))?;
        // SAFETY: fsync on the folder's open descriptor.
        #[allow(unsafe_code)]
        let synced = unsafe { libc::fsync(fd.as_raw_fd()) };
        if synced != 0 {
            return Err(Fail::Other);
        }
        Ok(())
    };
    let state = if std::fs::metadata(&receipt).is_ok() {
        super::read(&receipt)?
    } else {
        json!({})
    };
    let Value::Object(state_map) = &state else {
        return Err(Fail::Other);
    };
    let Some(approve) = approve else {
        require(
            !truthy(state_map.get("pending").unwrap_or(&Value::Null)),
            "github_creation_unknown_check_github",
        )?;
        require(
            !state_map.contains_key("created"),
            "github_repository_already_created",
        )?;
        let p = proposal(repo, auto_init)?;
        persist(&json!({"plan": p}))?;
        return Ok(p);
    };
    let empty = json!({});
    let p = state_map.get("plan").unwrap_or(&empty);
    let key = |k: &str| p.get(k).ok_or(Fail::Other);
    // In Python's order: `p.get` fails only once the approval has the digest's shape.
    let matches = valid("[a-f0-9]{64}", approve)
        && {
            let Value::Object(pm) = p else {
                return Err(Fail::Other);
            };
            same(&json!(approve), get(p, "plan_sha256")) && {
                let mut rest = pm.clone();
                rest.shift_remove("plan_sha256");
                approve == sha(&encode(&Value::Object(rest)))
            }
        }
        && key("repo")?.as_str().ok_or(Fail::Other)?.to_lowercase() == repo.to_lowercase()
        && key("auto_init")? == &Value::Bool(auto_init);
    require(matches, "approval_mismatch")?;
    let p_repo = p["repo"].as_str().unwrap().to_string();
    if truthy(state_map.get("pending").unwrap_or(&Value::Null)) {
        // Observe the result for reconciliation. An unconfirmed name has no trustworthy ID.
        require(same_actor(p)?, "github_actor_changed")?;
        let (found, _) = api(&format!("repos/{p_repo}"), None, true, false)?;
        return Err(Fail::Invalid(
            if found.is_some() {
                "github_creation_unconfirmed_repository_exists"
            } else {
                "github_creation_unknown_check_github"
            }
            .into(),
        ));
    }
    let created = if let Some(created) = state_map.get("created") {
        require(same_actor(p)?, "github_actor_changed")?;
        created.clone()
    } else {
        require(
            same(&proposal(repo, auto_init)?, p),
            "github_proposal_changed",
        )?;
        require(same_actor(p)?, "github_actor_changed")?;
        persist(&json!({"plan": p, "pending": true}))?;
        let endpoint = key("endpoint")?;
        let name = p_repo.split('/').nth(1).ok_or(Fail::Other)?;
        let body = json!({"name": name, "private": true, "auto_init": auto_init});
        // A non-string endpoint is a TypeError in `subprocess.run`, which `_api` does not catch.
        let endpoint = endpoint.as_str().ok_or(Fail::Other)?;
        let made = api(endpoint, Some(&body), false, false).and_then(|(row, _)| {
            let row = row.unwrap_or(Value::Null);
            metadata(&p_repo, &row, Some(key("owner_id")?))
        });
        let created = match made {
            Ok(c) => c,
            Err(Fail::Invalid(_)) => {
                return Err(Fail::Invalid("github_creation_unknown_check_github".into()));
            }
            Err(e) => return Err(e),
        };
        persist(&json!({"plan": p, "created": created}))?;
        created
    };
    let (row, _) = api_get(&format!("repos/{p_repo}"))?;
    let result = metadata(&p_repo, &row, Some(key("owner_id")?))?;
    require(same(&result, &created), "github_repository_changed")?;
    drop(fd);
    Ok(result)
}
