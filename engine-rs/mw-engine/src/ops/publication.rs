//! Port of `engine/publication.py`: authenticated Git mirroring and compare-and-swap publication of
//! mature branches. Owner of the `PUBLICATION` operations (`git.connect`, `git.fetch`,
//! `git.publish`).
//!
//! `git.connect` reads a credential URL with a port of `urllib.parse.urlsplit`; a host part with
//! non-ASCII text (Python checks it under NFKC) or brackets (IPv6 literals) goes to Python before
//! any effect.

use super::Owner;
use super::github_app;
use super::ops as factory;
use super::quality_assets;
use super::scopes;
use super::signals;
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Map, Value, json};
use std::io::Read;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

pub const OWNER: Owner = Owner {
    module: "publication",
    ops: &["git.connect", "git.fetch", "git.publish"],
    calls: &["ontology.index", "integrations.send"],
    handle,
};

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn item<'a>(v: &'a Value, k: &str) -> Result<&'a Value, Error> {
    py::item(v, k)
}

fn get<'a>(v: &'a Value, k: &str) -> Result<&'a Value, Error> {
    static NONE: Value = Value::Null;
    py::get(v, k, &NONE)
}

fn has(container: &Value, x: &str) -> Result<bool, Error> {
    py::within(container, &json!(x))
}

/// A string read from stored data or arguments where Python concatenates or formats it.
fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// `core.safe(value)` for any JSON value.
fn safe(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            mw_store::safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// A record key read from stored data.
pub fn key(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => Ok(s.clone()),
        Value::Array(_) | Value::Object(_) => Err(Error::raised("ProgrammingError")),
        _ => Err(Error::new(FALLBACK, "non-text record key")),
    }
}

/// `c.put(kind, id, data, expected)` with Python's `rev == expected` (`None` skips the check).
pub fn put(
    c: &Store,
    kind: &str,
    id: &str,
    data: &Value,
    expected: &Value,
) -> Result<Value, Error> {
    let data = data.as_object().ok_or_else(|| Error::raised("TypeError"))?;
    if expected.is_null() {
        return c.put(kind, id, data, None);
    }
    require(c.in_transaction(), "unlocked", "")?;
    let rev = match c.get(kind, id)? {
        Some(v) => py::get(&v, "rev", &json!(0))?.clone(),
        None => json!(0),
    };
    if !py::eq(&rev, expected) {
        return Err(Error::new(
            "stale_revision",
            format!("{kind} {id} at {}", py::str(&rev)),
        ));
    }
    let rev = rev
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "non-integer revision"))?;
    c.put(kind, id, data, Some(rev))
}

/// `re.fullmatch("[a-f0-9]{40,64}", s)`.
fn sha_text(s: &str) -> bool {
    (40..=64).contains(&s.len()) && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

// ---- Calls into other modules.

/// `delivery.heads(project)`.
fn delivery_heads(project: &Value) -> Result<Value, Error> {
    super::delivery::heads(project)
}

/// What `publication` reads of `delivery.preflight(c, cand, review=True)`, which returns
/// `(ticket, project, _, manifest, _, key)`: `(ticket, project, manifest, key)`.
type Preflight = (Value, Value, Value, Value);

/// `delivery.preflight(c, cand, review=True)`.
fn delivery_preflight(c: &mut Store, cand: &Value) -> Result<Preflight, Error> {
    let (ticket, project, _, manifest, _, key) = super::delivery::preflight(c, cand, true)?;
    Ok((ticket, project, manifest, key))
}

/// `delivery.report(c, candidate, key)`.
fn delivery_report(c: &mut Store, candidate: &Value, key: &Value) -> Result<Value, Error> {
    super::delivery::report(c, candidate, key, false)
}

/// `delivery.guard(c, ticket, attempt)`.
fn delivery_guard(c: &mut Store, ticket: &Value, attempt: &Value) -> Result<(), Error> {
    super::delivery::guard(c, ticket, attempt).map(|_| ())
}

/// `delivery.disclosure(t, p, cand, proof)`.
fn delivery_disclosure(t: &Value, p: &Value, cand: &Value, proof: &Value) -> Result<Value, Error> {
    super::delivery::disclosure(t, p, cand, proof)
}

/// `delivery.git(path, *args, binary=True)`, as `quality_assets.verify` calls it.
fn delivery_git(path: &Value, args: &[Value]) -> Result<Vec<u8>, Error> {
    super::delivery::git_fn(path, args, None)
}

/// `github_actions.pull(c, app, number)`.
fn github_pull(c: &mut Store, app: &Value, number: &Value) -> Result<Value, Error> {
    super::github_actions::pull(c, app, number)
}

/// `work.finish(c, work.current(c, ticket), "observing", "awaiting external review", hold=True,
/// authorized=False, review_handoff=receipt)`.
fn work_finish_review(c: &mut Store, ticket: &Value, receipt: &Value) -> Result<(), Error> {
    let slot = super::work::current(c, ticket)?;
    let fields = json!({"hold": true, "authorized": false, "review_handoff": receipt});
    super::work::finish(
        c,
        &slot,
        "observing",
        &json!("awaiting external review"),
        fields,
    )?;
    Ok(())
}

// ---- Git.

/// Standard base64 with padding.
fn b64encode(data: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for chunk in data.chunks(3) {
        let b = [
            chunk[0],
            *chunk.get(1).unwrap_or(&0),
            *chunk.get(2).unwrap_or(&0),
        ];
        let n = (u32::from(b[0]) << 16) | (u32::from(b[1]) << 8) | u32::from(b[2]);
        for i in 0..4 {
            if i <= chunk.len() {
                out.push(ALPHABET[(n >> (18 - 6 * i) & 63) as usize] as char);
            } else {
                out.push('=');
            }
        }
    }
    out
}

/// `subprocess.run(argv, env=env, capture_output=True, timeout=60)`: exit status and stdout.
fn run(argv: &[String], env: &[(&str, String)]) -> Result<(bool, Vec<u8>), Error> {
    let (program, rest) = argv
        .split_first()
        .ok_or_else(|| Error::raised("IndexError"))?;
    for arg in argv {
        if arg.contains('\0') {
            return Err(Error::raised("ValueError"));
        }
    }
    let mut command = Command::new(program);
    command.args(rest).env_clear();
    for (k, v) in env {
        command.env(k, v);
    }
    command
        .stdin(Stdio::inherit())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = command.spawn().map_err(|e| py::os_error(&e))?;
    let mut out = child.stdout.take().expect("stdout");
    let mut err = child.stderr.take().expect("stderr");
    let reader = std::thread::spawn(move || {
        let mut b = Vec::new();
        let _ = out.read_to_end(&mut b);
        b
    });
    let drain = std::thread::spawn(move || {
        let mut b = Vec::new();
        let _ = err.read_to_end(&mut b);
    });
    let deadline = Instant::now() + Duration::from_secs(60);
    let status = loop {
        match child.try_wait().map_err(|e| py::os_error(&e))? {
            Some(status) => break status,
            None if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(Error::raised("TimeoutExpired"));
            }
            None => std::thread::sleep(Duration::from_millis(2)),
        }
    };
    let stdout = reader.join().unwrap_or_default();
    let _ = drain.join();
    Ok((status.success(), stdout))
}

/// `invoke(c, r, *args)`: one git command against a registered remote, with its credential.
/// `closed`: files that the factory cannot send out by itself. GitHub takes them only with a
/// right that the App never asks for.
pub fn closed(c: &Store, project: &Value) -> Result<Vec<String>, Error> {
    let yes = json!(true);
    let mut sends: Vec<(String, Vec<bool>)> = Vec::new();
    for r in c.all("git_remote")? {
        if py::eq(item(&r, "project")?, project)
            && py::truthy(py::get(&r, "enabled", &yes)?)
            && has(item(&r, "actions")?, "publish")?
        {
            // A dict key: a list or a dict cannot be one.
            let repo = item(&r, "repo")?;
            py::hashable(repo)?;
            let repo = text(repo)?.to_string();
            let app = py::truthy(get(&r, "github_app")?);
            match sends.iter_mut().find(|(name, _)| *name == repo) {
                Some((_, apps)) => apps.push(app),
                None => sends.push((repo, vec![app])),
            }
        }
    }
    sends.sort_by(|a, b| a.0.cmp(&b.0));
    Ok(sends
        .into_iter()
        .filter(|(_, apps)| apps.iter().all(|a| *a))
        .map(|(repo, _)| repo + "/.github/workflows/*")
        .collect())
}

pub fn invoke(c: &mut Store, r: &Value, args: &[&str]) -> Result<String, Error> {
    let project = c.need_value("project", item(r, "project")?)?;
    let path = py::value::getitem_value(item(&project, "mirrors")?, item(r, "repo")?)?.clone();
    let app = get(r, "github_app")?.clone();
    let path_var = std::env::var("PATH").map_err(|_| Error::raised("KeyError"))?;
    let remote = py::truthy(&app) || py::truthy(get(r, "credential")?);
    let mut env: Vec<(&str, String)> = vec![
        ("PATH", path_var),
        ("HOME", "/nonexistent".into()),
        ("GIT_CONFIG_NOSYSTEM", "1".into()),
        ("GIT_CONFIG_GLOBAL", "/dev/null".into()),
        ("GIT_TERMINAL_PROMPT", "0".into()),
        (
            "GIT_ALLOW_PROTOCOL",
            if remote { "https" } else { "file" }.into(),
        ),
    ];
    if remote {
        let token = if py::truthy(&app) {
            let binding = github_app::binding(c, r)?;
            let url = format!(
                "https://github.com/{}.git",
                text(item(&binding, "repository")?)?
            );
            let ok = py::eq(item(r, "url")?, &json!(url))
                && py::eq(item(r, "repo")?, item(&binding, "repo")?);
            require(ok, "github_target_changed", "")?;
            let level = if args.first() == Some(&"push") {
                "write"
            } else {
                "read"
            };
            github_app::token(c, &binding, &json!({"contents": level}))?
        } else {
            let action = json!(format!("git:{}", text(item(r, "id")?)?));
            factory::secret(
                c,
                item(r, "credential")?,
                &action,
                item(r, "project")?,
                &Value::Null,
                false,
            )?
        };
        let auth = b64encode(format!("x-access-token:{token}").as_bytes());
        env.push(("GIT_CONFIG_COUNT", "1".into()));
        env.push(("GIT_CONFIG_KEY_0", "http.extraheader".into()));
        env.push(("GIT_CONFIG_VALUE_0", format!("Authorization: Basic {auth}")));
    }
    let mut argv: Vec<String> = vec!["git".into(), "-C".into(), text(&path)?.to_string()];
    for a in [
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "http.followRedirects=false",
        "-c",
        "credential.helper=",
    ] {
        argv.push(a.into());
    }
    argv.extend(args.iter().map(|a| a.to_string()));
    let (ok, stdout) = run(&argv, &env)?;
    require(
        ok,
        "git_remote_error",
        args.first().copied().unwrap_or_default(),
    )?;
    Ok(py::strip(py::decode(&stdout)?).to_string())
}

/// `head(c, r, ref)`: the remote's commit for `ref`, or `""` when it has none.
pub fn head(c: &mut Store, r: &Value, reference: &Value) -> Result<String, Error> {
    let url = text(item(r, "url")?)?.to_string();
    let reference = text(reference)?.to_string();
    let row = invoke(c, r, &["ls-remote", "--refs", &url, &reference])?;
    if row.is_empty() {
        return Ok(String::new());
    }
    let parts = py::split(&row);
    let [sha, name] = parts.as_slice() else {
        return Err(Error::raised("ValueError"));
    };
    require(*name == reference && sha_text(sha), "git_ref", "")?;
    Ok(sha.to_string())
}

/// `observed_base(c, project, repo, base)`: a mirror alone cannot attest which remote supplied its
/// current tip.
pub fn observed_base(
    c: &mut Store,
    project: &Value,
    repo: &str,
    base: &Value,
) -> Result<Value, Error> {
    let empty = json!({});
    let seen = c
        .get(
            "git_observation",
            &hash(&json!([item(project, "id")?, repo]))?,
        )?
        .unwrap_or_else(|| empty.clone());
    let blank = json!("");
    let remote = c
        .get_value("git_remote", py::get(&seen, "remote", &blank)?)?
        .unwrap_or_else(|| empty.clone());
    let truth = json!(true);
    let ok = py::truthy(&remote)
        && has(item(&remote, "actions")?, "fetch")?
        && py::truthy(py::get(&remote, "enabled", &truth)?)
        && py::eq(item(&remote, "project")?, item(project, "id")?)
        && py::eq(item(&remote, "repo")?, &json!(repo))
        && py::eq(item(&seen, "remote_revision")?, item(&remote, "rev")?)
        && py::eq(item(&seen, "project_revision")?, item(project, "rev")?)
        && py::eq(
            item(&seen, "ref")?,
            &json!(format!("refs/heads/{}", text(item(project, "branch")?)?)),
        )
        && py::eq(item(&seen, "pin")?, base)
        && py::eq(base, py::value::getitem(&delivery_heads(project)?, repo)?);
    require(ok, "untracked_commit", "")?;
    let mut out = Map::new();
    for k in [
        "remote",
        "remote_revision",
        "project_revision",
        "ref",
        "pin",
    ] {
        out.insert(k.into(), item(&seen, k)?.clone());
    }
    Ok(Value::Object(out))
}

/// `check_bases(c, remote, branch, candidate, upstream)`.
pub fn check_bases(
    c: &mut Store,
    remote: &Value,
    branch: &Value,
    candidate: &Value,
    upstream: &Value,
) -> Result<(), Error> {
    let repo = item(remote, "repo")?.clone();
    let reference = json!(format!("refs/heads/{}", text(branch)?));
    let current = head(c, remote, &reference)?;
    let base = py::value::getitem_value(item(candidate, "bases")?, &repo)?;
    require(py::eq(&json!(current), base), "stale_base", "")?;
    let Value::Object(upstream) = upstream else {
        return Err(Error::raised("AttributeError"));
    };
    for (other, seen) in upstream {
        if !py::eq(&json!(other), &repo) {
            let source = c.need_value("git_remote", item(seen, "remote")?)?;
            let current = head(c, &source, item(seen, "ref")?)?;
            require(
                py::eq(&json!(current), item(seen, "pin")?),
                "stale_base",
                "",
            )?;
        }
    }
    Ok(())
}

const AGAIN: &str = "The change was checked again after its push. Send it again with git.publish, with the same arguments as before. Then the push and the text of the pull request name the check that counts.";

/// `same_proof(proof, push)`.
pub fn same_proof(proof: &Value, push: &Value) -> Result<(), Error> {
    if !py::eq(item(proof, "run")?, item(push, "proof")?) {
        return Err(Error::new("proof_required", "").with_next(AGAIN));
    }
    Ok(())
}

/// `requested(c, p, push)`: whether a pull request was sent for this push, through any of the
/// project's routes.
pub fn requested(c: &Store, p: &Value, push: &str) -> Result<bool, Error> {
    for r in c.all("route")? {
        if !py::eq(item(&r, "project")?, item(p, "id")?) {
            continue;
        }
        let id = hash(&json!([c.instance, item(&r, "id")?, "pr", push]))?;
        if c.get("effect", &id)?.is_some_and(|e| py::truthy(&e)) {
            return Ok(true);
        }
    }
    Ok(false)
}

/// `check_pull_request(c, effect)`: a confirmed push can precede the first PR send by an arbitrary
/// interval. Returns `(ticket, repo)`.
pub fn check_pull_request(c: &mut Store, effect: &Value) -> Result<(Value, Value), Error> {
    let remote = c.need_value("git_remote", item(effect, "remote")?)?;
    let ident = hash(&json!([
        c.instance,
        item(&remote, "id")?,
        item(&remote, "rev")?,
        item(effect, "ref")?,
        item(effect, "sha")?,
    ]))?;
    let ok =
        py::eq(&json!(ident), item(effect, "id")?) && has(item(&remote, "actions")?, "publish")?;
    require(ok, "verified_publication_required", "")?;
    let candidate = c.need_value("candidate", item(effect, "candidate")?)?;
    let (ticket, project, manifest, key) = delivery_preflight(c, &candidate)?;
    let proof = c.need_value("proof", item(&candidate, "id")?)?;
    let ok = py::truthy(item(&proof, "passed")?)
        && py::eq(item(&proof, "key")?, &key)
        && py::eq(item(&proof, "verifier")?, &json!(c.instance));
    require(ok, "proof_required", "")?;
    same_proof(&proof, effect)?;
    let current = head(c, &remote, item(effect, "ref")?)?;
    require(
        py::eq(&json!(current), item(effect, "sha")?),
        "stale_remote",
        "",
    )?;
    let empty = json!({});
    let upstream = py::get(item(&manifest, "reconciliation")?, "upstream", &empty)?.clone();
    check_bases(c, &remote, item(&project, "branch")?, &candidate, &upstream)?;
    Ok((ticket, item(&remote, "repo")?.clone()))
}

/// `review_target(c, ticket, target)`: bind the review destination before any attempt spends its
/// reservation.
pub fn review_target(c: &mut Store, ticket: &Value, target: &Value) -> Result<Value, Error> {
    let shape = match target {
        Value::Object(m) => {
            m.len() == 4
                && ["remote", "revision", "route", "route_revision"]
                    .iter()
                    .all(|k| m.contains_key(*k))
                && {
                    let int = |v: &Value| matches!(v, Value::Number(n) if n.is_i64() || n.is_u64());
                    int(&m["revision"]) && int(&m["route_revision"])
                }
        }
        _ => false,
    };
    require(shape, "review_target", "")?;
    let remote = c.need("git_remote", &safe(&target["remote"])?)?;
    let route = c.need("route", &safe(&target["route"])?)?;
    let ok = (|| -> Result<bool, Error> {
        let scope = item(ticket, "scope")?;
        if !py::truthy(scope) {
            return Ok(false);
        }
        let allowed = json!([format!("{}/**", text(item(&remote, "repo")?)?)]);
        Ok(scopes::within(scope, &allowed)?
            && !py::truthy(get(ticket, "prd")?)
            && py::eq(item(ticket, "project")?, item(&route, "project")?)
            && py::eq(item(&route, "project")?, item(&remote, "project")?)
            && py::eq(item(&remote, "rev")?, &target["revision"])
            && has(item(&remote, "actions")?, "publish")?
            && py::eq(item(&route, "rev")?, &target["route_revision"])
            && has(item(&route, "actions")?, "pr")?
            && py::truthy(item(&route, "enabled")?)
            && py::eq(item(&route, "provider")?, &json!("github"))
            && py::eq(get(&remote, "github_app")?, get(&route, "github_app")?)
            && py::eq(get(&route, "github_app")?, item(&route, "id")?)
            && py::eq(item(&route, "id")?, item(&remote, "id")?)
            && {
                let url = text(item(&remote, "url")?)?;
                let url = url.strip_suffix(".git").unwrap_or(url);
                url.ends_with(&format!("/{}", text(item(&route, "target")?)?))
            })
    })()?;
    require(ok, "review_target", "")?;
    let app = github_app::binding(c, &remote)?;
    let project = c.need_value("project", item(ticket, "project")?)?;
    let source = github_app::repository(&project, text(item(&remote, "repo")?)?)?;
    let ok = py::eq(item(&app, "repo")?, item(&remote, "repo")?)
        && py::eq(item(&app, "repository")?, item(&route, "target")?)
        && py::eq(item(&route, "target")?, item(&source, "repo")?)
        && py::eq(item(&app, "repository_id")?, item(&source, "id")?)
        && py::eq(item(&app, "branch")?, item(&source, "branch")?)
        && has(item(&app, "actions")?, "publish")?;
    require(ok, "review_target", "")?;
    Ok(app)
}

/// `review_plan(c, a, t, cand, proof, app, eid, body)`: pin this attempt and disclosure before the
/// first possible remote write.
#[allow(clippy::too_many_arguments)]
pub fn review_plan(
    c: &Store,
    a: &Value,
    t: &Value,
    cand: &Value,
    proof: &Value,
    app: &Value,
    eid: &str,
    body: &Value,
) -> Result<Value, Error> {
    let keys_ok = a.as_object().is_some_and(|m| {
        let rest: Vec<&String> = m
            .keys()
            .filter(|k| *k != "approve" && *k != "previous")
            .collect();
        rest.len() == 4
            && ["id", "route", "candidate", "expected"]
                .iter()
                .all(|k| m.contains_key(*k))
    });
    require(
        c.actor == c.role && c.role == "owner" && keys_ok,
        "authority",
        "",
    )?;
    let ok = py::eq(item(t, "state")?, &json!("integrating"))
        && py::eq(item(t, "candidate")?, item(cand, "id")?)
        && !py::truthy(get(proof, "pending_prd")?)
        && py::truthy(get(item(proof, "plan")?, "review_only")?);
    require(ok, "review_proof", "")?;
    let mut submitted = get(t, "review_submission")?.clone();
    let request = hash(&json!([c.instance, item(a, "route")?, "pr", eid]))?;
    if py::truthy(&submitted) && !py::eq(item(&submitted, "proof")?, item(proof, "run")?) {
        // It was approved together with its proof, so another proof needs another approval.
        // Once a pull request may be out there, it cannot be taken back, and nothing is approved
        // for a second time.
        let sent = c
            .get("effect", &request)?
            .unwrap_or_else(|| json!({"state": "retry"}));
        if !py::eq(item(&sent, "state")?, &json!("retry")) {
            return Err(Error::new("review_changed", "").with_next(
                "The change was checked again after its pull request was approved and sent. Settle that pull request by hand.",
            ));
        }
        submitted = Value::Null;
    }
    let blank = json!("");
    let repo = item(app, "repo")?;
    let mut plan = json!({
        "instance": c.instance, "ticket": item(t, "id")?,
        "revision": py::sub(item(t, "rev")?, &json!(i64::from(py::truthy(&submitted))))?,
        "attempt": item(t, "attempt")?, "candidate": item(cand, "id")?, "proof": item(proof, "run")?,
        "target": item(t, "review_target")?, "repository": item(app, "repository")?,
        "repository_id": item(app, "repository_id")?, "previous": py::get(a, "previous", &blank)?,
        "head": py::value::getitem_value(item(cand, "pins")?, repo)?,
        "base": py::value::getitem_value(item(cand, "bases")?, repo)?,
        "disclosure": body, "publication": eid,
        "pull_request": request,
    });
    plan["plan_sha256"] = json!(hash(&plan)?);
    require(
        !py::truthy(&submitted) || py::eq(&submitted, &plan),
        "review_changed",
        "",
    )?;
    Ok(plan)
}

/// `type(v) is int`.
fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `confirm_review(c, plan, push, pr)`: credit only a fresh, exact recipient witness. Keep a lost
/// witness unscored.
pub fn confirm_review(
    c: &mut Store,
    plan: &Value,
    push: &Value,
    pr: &Value,
) -> Result<Value, Error> {
    let route = c.need_value("route", item(item(plan, "target")?, "route")?)?;
    let number = get(pr, "number")?.clone();
    let ok = py::eq(item(push, "id")?, item(plan, "publication")?)
        && py::eq(item(push, "state")?, &json!("confirmed"))
        && py::eq(item(push, "receipt")?, item(push, "sha")?)
        && py::eq(item(push, "sha")?, item(plan, "head")?)
        && py::eq(item(push, "proof")?, item(plan, "proof")?)
        && py::eq(item(push, "candidate")?, item(plan, "candidate")?)
        && py::eq(item(push, "ticket")?, item(plan, "ticket")?)
        && py::eq(item(pr, "project")?, item(&route, "project")?)
        && py::eq(item(pr, "revision")?, item(&route, "rev")?)
        && py::eq(item(pr, "route")?, item(&route, "id")?)
        && py::eq(item(pr, "action")?, &json!("pr"))
        && py::eq(item(pr, "id")?, item(plan, "pull_request")?)
        && py::eq(item(pr, "state")?, &json!("delivered"))
        && is_int(&number)
        && py::lt(&json!(0), &number)?
        && is_int(item(pr, "receipt")?)
        && py::eq(
            item(pr, "fingerprint")?,
            &json!(hash(item(plan, "disclosure")?)?),
        );
    require(ok, "review_evidence", "")?;
    let ticket = c.need_value("ticket", item(plan, "ticket")?)?;
    let ok = py::eq(get(&ticket, "review_submission")?, plan)
        && py::eq(
            item(&ticket, "rev")?,
            &py::add(item(plan, "revision")?, &json!(1))?,
        );
    require(ok, "review_changed", "")?;
    let app = review_target(c, &ticket, item(plan, "target")?)?;
    let live = github_pull(c, &app, &number)?;
    let (head_ref, base) = (item(&live, "head")?.clone(), item(&live, "base")?.clone());
    let empty = json!({});
    let ok = py::eq(item(&live, "id")?, item(pr, "receipt")?)
        && py::eq(item(&live, "state")?, &json!("open"))
        && item(&live, "draft")? == &json!(false)
        && item(&live, "auto_merge")?.is_null()
        && py::eq(
            get(py::or(get(&head_ref, "repo")?, &empty), "id")?,
            item(&app, "repository_id")?,
        )
        && py::eq(item(&head_ref, "sha")?, item(plan, "head")?)
        && py::eq(item(&base, "sha")?, item(plan, "base")?)
        && get(&live, "body")?.is_string();
    require(ok, "review_request", "")?;
    let sent = json!({
        "head": item(&head_ref, "ref")?, "base": item(&base, "ref")?, "title": item(&live, "title")?,
        "body": text(item(&live, "body")?)?.replace("\r\n", "\n"),
    });
    let path = format!("/repos/{}/pulls", text(item(&route, "target")?)?);
    require(
        py::eq(
            item(pr, "precondition")?,
            &json!(hash(&json!([path, sent]))?),
        ),
        "review_disclosure",
        "",
    )?;
    check_pull_request(c, push)?;
    let receipt = py::merge(
        plan,
        json!({"number": number, "item": item(pr, "receipt")?}),
    );
    work_finish_review(c, item(&ticket, "id")?, &receipt)?;
    Ok(receipt)
}

/// `pull_body(t, p, cand, proof, target)`.
pub fn pull_body(
    t: &Value,
    p: &Value,
    cand: &Value,
    proof: &Value,
    target: &str,
) -> Result<Value, Error> {
    let title = format!("{} {}", text(item(t, "id")?)?, text(item(t, "title")?)?);
    let head = py::slice(target, Some(11), None);
    let body = canonical(&delivery_disclosure(t, p, cand, proof)?)
        .map_err(|_| Error::raised("ValueError"))?;
    Ok(json!({"title": title, "head": head, "base": item(p, "branch")?, "body": body}))
}

// ---- urllib.parse.urlsplit, for the parts `git.connect` checks.

/// The parts of `urlsplit(url)` that `git.connect` reads: truthiness of each is what matters.
struct Split {
    scheme: String,
    hostname: bool,
    username: bool,
    password: bool,
    query: String,
    fragment: String,
}

const C0_OR_SPACE: &[char] = &[
    '\x00', '\x01', '\x02', '\x03', '\x04', '\x05', '\x06', '\x07', '\x08', '\t', '\n', '\x0b',
    '\x0c', '\r', '\x0e', '\x0f', '\x10', '\x11', '\x12', '\x13', '\x14', '\x15', '\x16', '\x17',
    '\x18', '\x19', '\x1a', '\x1b', '\x1c', '\x1d', '\x1e', '\x1f', ' ',
];

/// `urllib.parse.urlsplit(url)` (CPython 3.14) for a `str`. Netlocs Python checks under NFKC
/// normalization or as bracketed IPv6 literals go to Python.
fn urlsplit(url: &str) -> Result<Split, Error> {
    let url: String = url
        .trim_start_matches(C0_OR_SPACE)
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let mut scheme = String::new();
    let mut rest = url.as_str();
    if let Some(i) = rest.find(':')
        && i > 0
        && rest.chars().next().is_some_and(|c| c.is_ascii_alphabetic())
        && rest[..i]
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'))
    {
        scheme = rest[..i].to_ascii_lowercase();
        rest = &rest[i + 1..];
    }
    let mut netloc = "";
    if let Some(after) = rest.strip_prefix("//") {
        let delim = after.find(['/', '?', '#']).unwrap_or(after.len());
        netloc = &after[..delim];
        rest = &after[delim..];
        if netloc.contains(['[', ']']) {
            return Err(Error::new(FALLBACK, "bracketed host in a Git URL"));
        }
    }
    let mut fragment = "";
    if let Some((before, after)) = rest.split_once('#') {
        rest = before;
        fragment = after;
    }
    let mut query = "";
    if let Some((_, after)) = rest.split_once('?') {
        query = after;
    }
    if !netloc.is_ascii() {
        return Err(Error::new(FALLBACK, "non-ASCII host in a Git URL"));
    }
    let (userinfo, hostinfo) = match netloc.rsplit_once('@') {
        Some((user, host)) => (Some(user), host),
        None => (None, netloc),
    };
    let hostname = hostinfo.split(':').next().unwrap_or_default();
    let (username, password) = match userinfo {
        Some(info) => match info.split_once(':') {
            Some((user, pass)) => (!user.is_empty(), !pass.is_empty()),
            None => (!info.is_empty(), false),
        },
        None => (false, false),
    };
    Ok(Split {
        scheme,
        hostname: !hostname.is_empty(),
        username,
        password,
        query: query.to_string(),
        fragment: fragment.to_string(),
    })
}

/// `urlsplit(value)` for any JSON value: falsy values parse as `""`, other non-strings raise.
fn urlsplit_value(v: &Value) -> Result<Split, Error> {
    match v {
        Value::String(s) => urlsplit(s),
        Value::Array(_) | Value::Object(_) => Err(Error::raised("TypeError")),
        other if !py::truthy(other) => urlsplit(""),
        _ => Err(Error::raised("AttributeError")),
    }
}

/// `Path(url)` checks of `git.connect` for a local remote: the resolved directory outside the
/// home, or `None` when it is not one.
fn local_directory(c: &Store, url: &Value) -> Result<Option<String>, Error> {
    let Value::String(s) = url else {
        return Err(Error::raised("TypeError"));
    };
    if s.contains('\0') || (s.starts_with("//") && !s.starts_with("///")) {
        return Err(Error::new(
            FALLBACK,
            "local Git path outside Rust's exact range",
        ));
    }
    if !s.starts_with('/') {
        return Ok(None);
    }
    let Ok(resolved) = std::fs::canonicalize(s) else {
        return Ok(None);
    };
    let home = std::fs::canonicalize(&c.home).unwrap_or_else(|_| c.home.clone());
    if !resolved.is_dir() || resolved.starts_with(&home) {
        return Ok(None);
    }
    let text = resolved
        .to_str()
        .ok_or_else(|| Error::new(FALLBACK, "non-UTF-8 path"))?;
    Ok(Some(text.to_string()))
}

fn connect(c: &mut Store, a: &Value, ident: &str) -> Result<Value, Error> {
    require(
        c.get("github_app", ident)?.is_none(),
        "github_binding_conflict",
        "",
    )?;
    let p = c.need_value("project", item(a, "project")?)?;
    let ok = py::within(item(&p, "mirrors")?, item(a, "repo")?)? && {
        let actions = py::iterate(item(a, "actions")?)?;
        let mut all = true;
        for x in &actions {
            py::hashable(x)?;
            if !(py::eq(x, &json!("fetch")) || py::eq(x, &json!("publish"))) {
                all = false;
            }
        }
        all
    };
    require(ok, "repository", "")?;
    let mut a = a.clone();
    if py::truthy(get(&a, "credential")?) {
        let u = urlsplit_value(item(&a, "url")?)?;
        let ok = u.scheme == "https"
            && u.hostname
            && !(u.username || u.password || !u.query.is_empty() || !u.fragment.is_empty());
        require(ok, "git_url", "")?;
        let grant = c.need_value("grant", &a["credential"])?;
        require(
            py::eq(get(&grant, "url")?, &a["url"]),
            "unapproved_target",
            "",
        )?;
    } else {
        let resolved = local_directory(c, item(&a, "url")?)?;
        let Some(resolved) = resolved else {
            return Err(Error::new("git_url", ""));
        };
        a["url"] = json!(resolved);
    }
    let ok = !has(&a["actions"], "publish")? || get(&a, "zero_charge")? == &json!(true);
    require(ok, "spend_denied", "")?;
    let mut data = Map::new();
    for k in [
        "url",
        "repo",
        "actions",
        "credential",
        "zero_charge",
        "project",
    ] {
        if let Some(v) = a.get(k) {
            data.insert(k.into(), v.clone());
        }
    }
    let zero = json!(0);
    let expected = py::get(&a, "expected", &zero)?.clone();
    put(c, "git_remote", ident, &Value::Object(data), &expected)
}

fn fetch(c: &mut Store, r: &Value, p: &Value, ident: &str) -> Result<Value, Error> {
    let repo = item(r, "repo")?.clone();
    let reference = json!(format!("refs/heads/{}", text(item(p, "branch")?)?));
    let base = py::value::getitem_value(&delivery_heads(p)?, &repo)?.clone();
    let observed = head(c, r, &reference)?;
    require(!observed.is_empty(), "missing_remote", "")?;
    let url = text(item(r, "url")?)?.to_string();
    let reference_text = text(&reference)?.to_string();
    invoke(
        c,
        r,
        &[
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            &url,
            &reference_text,
        ],
    )?;
    require(
        invoke(c, r, &["rev-parse", "FETCH_HEAD"])? == observed,
        "stale_remote",
        "",
    )?;
    let base_text = text(&base)?.to_string();
    invoke(
        c,
        r,
        &["merge-base", "--is-ancestor", &base_text, &observed],
    )?;
    let empty = json!({});
    let assets = py::get(p, "preserved_assets", &empty)?;
    let files = py::value::dict_get(assets, &repo)?
        .cloned()
        .unwrap_or(Value::Null);
    if py::truthy(&files) {
        let mirror = py::value::getitem_value(item(p, "mirrors")?, &repo)?.clone();
        let mut git = delivery_git;
        quality_assets::verify(&mirror, &json!(observed), &files, &mut git)?;
    }
    invoke(
        c,
        r,
        &["update-ref", &reference_text, &observed, &base_text],
    )?;
    c.event(
        "source.refresh",
        ident,
        &json!({"project": item(p, "id")?, "repo": repo, "prior": base, "current": observed}),
    )?;
    let result = crate::call(c, "ontology.index", &json!({"project": item(p, "id")?}))?;
    let observation = json!({
        "project": item(p, "id")?, "repo": repo, "project_revision": item(p, "rev")?,
        "remote": ident, "remote_revision": item(r, "rev")?, "ref": reference, "pin": observed,
    });
    put(
        c,
        "git_observation",
        &hash(&json!([item(p, "id")?, repo]))?,
        &observation,
        &Value::Null,
    )?;
    Ok(result)
}

fn publish(c: &mut Store, a: &Value, r: &Value, p: &Value, ident: &str) -> Result<Value, Error> {
    let repo = item(r, "repo")?.clone();
    let cand = c.need_value("candidate", item(a, "candidate")?)?;
    let ticket = c.need_value("ticket", item(&cand, "ticket")?)?;
    let done = get(&ticket, "review_handoff")?.clone();
    let blank = json!("");
    if py::truthy(&done) {
        let target = item(&done, "target")?;
        let ok = c.actor == c.role
            && c.role == "owner"
            && py::eq(item(&done, "candidate")?, item(&cand, "id")?)
            && py::eq(item(target, "remote")?, &json!(ident))
            && py::eq(get(a, "route")?, item(target, "route")?)
            && py::eq(item(&done, "previous")?, py::get(a, "previous", &blank)?)
            && py::eq(item(&done, "plan_sha256")?, get(a, "approve")?);
        require(ok, "review_approval", "")?;
        return Ok(json!({
            "push": c.need_value("git_effect", item(&done, "publication")?)?,
            "pull_request": c.need_value("effect", item(&done, "pull_request")?)?,
            "review_handoff": done,
        }));
    }
    require(
        py::truthy(get(&ticket, "review_target")?) || a.get("approve").is_none(),
        "review_target",
        "",
    )?;
    let (t, p2, manifest, key_value) = delivery_preflight(c, &cand)?;
    let ok =
        py::eq(item(&p2, "id")?, item(p, "id")?) && py::within(item(&cand, "changed")?, &repo)?;
    require(ok, "repository", "")?;
    let target_review = get(&t, "review_target")?.clone();
    let mut app = Value::Null;
    if py::truthy(&target_review) {
        app = review_target(c, &t, &target_review)?;
        let changed = py::iterate(item(&cand, "changed")?)?;
        for x in &changed {
            py::hashable(x)?;
        }
        let ok = py::eq(&json!(ident), item(&target_review, "remote")?)
            && py::eq(get(a, "route")?, item(&target_review, "route")?)
            && !changed.is_empty()
            && changed.iter().all(|x| py::eq(x, &repo));
        require(ok, "review_target", "")?;
    }
    let empty = json!({});
    let upstream = py::get(item(&manifest, "reconciliation")?, "upstream", &empty)?.clone();
    if py::within(&upstream, &repo)? {
        let entry = py::value::getitem_value(&upstream, &repo)?;
        require(
            py::eq(item(entry, "remote")?, &json!(ident)),
            "wrong_upstream",
            "",
        )?;
    }
    let proof = delivery_report(c, item(&cand, "id")?, &key_value)?;
    let target = format!("refs/heads/agent/{}", safe(item(&t, "id")?)?);
    // Check the disclosure and destination before exposing even a mature branch.
    let mut body = Value::Null;
    if py::truthy(get(a, "route")?) {
        let route = c.need_value("route", &a["route"])?;
        let ok = py::eq(get(&route, "github_app")?, get(r, "github_app")?)
            && py::eq(item(&route, "project")?, item(p, "id")?)
            && py::eq(item(&route, "provider")?, &json!("github"))
            && py::truthy(item(&route, "enabled")?)
            && has(item(&route, "actions")?, "pr")?
            && {
                let url = text(item(r, "url")?)?;
                let url = url.strip_suffix(".git").unwrap_or(url);
                url.ends_with(&format!("/{}", text(item(&route, "target")?)?))
            };
        require(ok, "route", "")?;
        body = pull_body(&t, p, &cand, &proof, &target)?;
        signals::clean(item(&body, "body")?, 5000)?;
        let title = format!("{} {}", text(item(&t, "id")?)?, text(item(&t, "title")?)?);
        signals::clean(&json!(title), 500)?;
    }
    let prior = py::get(a, "previous", &blank)?.clone();
    if py::truthy(&prior) {
        require(sha_text(text(&prior)?), "expected_ref", "")?;
    }
    let expected = py::value::getitem_value(item(&cand, "pins")?, &repo)?.clone();
    let eid = hash(&json!([
        c.instance,
        ident,
        item(r, "rev")?,
        target,
        expected
    ]))?;
    let mut effect = c.get("git_effect", &eid)?;
    let mut plan = Value::Null;
    if py::truthy(&target_review) {
        plan = review_plan(c, a, &t, &cand, &proof, &app, &eid, &body)?;
        if a.get("approve").is_none() {
            return Ok(plan);
        }
        if !py::eq(&a["approve"], item(&plan, "plan_sha256")?) {
            return Err(Error::new("review_approval", "").with_next(
                "The approval is for another plan. Repeat the call without `approve` to see the plan as it is now, and have that one approved.",
            ));
        }
        require(
            effect.is_some() == py::truthy(get(&t, "review_submission")?),
            "effect_conflict",
            "",
        )?;
        if effect.is_none() {
            check_bases(c, r, item(p, "branch")?, &cand, &upstream)?;
            let current = head(c, r, &json!(target))?;
            require(py::eq(&json!(current), &prior), "stale_remote", "")?;
        }
        if !py::eq(get(&t, "review_submission")?, &plan) {
            let updated = py::merge(&t, json!({"review_submission": plan}));
            put(
                c,
                "ticket",
                &key(item(&t, "id")?)?,
                &updated,
                item(&t, "rev")?,
            )?;
        }
    }
    let effect = match effect.take() {
        Some(found) => {
            require(
                py::eq(item(&found, "prior")?, &prior),
                "effect_conflict",
                "",
            )?;
            if !py::eq(item(&found, "proof")?, item(&proof, "run")?) {
                // The same commit, checked again. The record keeps both.
                if !py::truthy(get(a, "route")?) && requested(c, p, &eid)? {
                    return Err(Error::new("route_required", "").with_next(
                        "A pull request was opened for this push. Name its `route` as well, so that its text names the check that counts.",
                    ));
                }
                let mut earlier = py::iterate(py::get(&found, "earlier_proofs", &json!([]))?)?;
                earlier.push(item(&found, "proof")?.clone());
                let updated = py::merge(
                    &found,
                    json!({"proof": item(&proof, "run")?, "earlier_proofs": earlier}),
                );
                put(c, "git_effect", &eid, &updated, &Value::Null)?
            } else {
                found
            }
        }
        None => {
            let data = json!({
                "prior": prior, "remote": ident, "ref": target, "sha": expected,
                "candidate": item(&cand, "id")?, "ticket": item(&t, "id")?, "state": "pending",
                "proof": item(&proof, "run")?,
            });
            let saved = put(c, "git_effect", &eid, &data, &Value::Null)?;
            c.checkpoint()?;
            saved
        }
    };
    let current = head(c, r, &json!(target))?;
    if !py::eq(&json!(current), &expected) {
        let ok =
            py::eq(&json!(current), &prior) && py::eq(item(&effect, "state")?, &json!("pending"));
        require(ok, "stale_remote", "")?;
        check_bases(c, r, item(p, "branch")?, &cand, &upstream)?;
        delivery_guard(c, item(&t, "id")?, item(&cand, "attempt")?)?;
        let expected_text = text(&expected)?.to_string();
        if py::truthy(&prior) {
            invoke(
                c,
                r,
                &["merge-base", "--is-ancestor", text(&prior)?, &expected_text],
            )?;
        }
        let lease = format!("--force-with-lease={target}:{}", text(&prior)?);
        let url = text(item(r, "url")?)?.to_string();
        let refspec = format!("{expected_text}:{target}");
        invoke(c, r, &["push", "--porcelain", &lease, &url, &refspec])?;
        let after = head(c, r, &json!(target))?;
        require(
            py::eq(&json!(after), &expected),
            "remote_reconciliation",
            "",
        )?;
    }
    let effect = if py::eq(item(&effect, "state")?, &json!("confirmed")) {
        effect
    } else {
        let updated = py::merge(&effect, json!({"state": "confirmed", "receipt": expected}));
        put(c, "git_effect", &eid, &updated, &Value::Null)?
    };
    if py::truthy(get(a, "route")?) {
        let args = json!({"route": a["route"], "action": "pr", "key": eid, "body": body});
        let request = hash(&json!([c.instance, a["route"], "pr", eid]))?;
        let sent = c.get("effect", &request)?.filter(py::truthy);
        let reworded = match &sent {
            Some(sent)
                if py::truthy(get(&effect, "earlier_proofs")?)
                    && !py::eq(item(sent, "state")?, &json!("retry"))
                    && !py::truthy(&target_review) =>
            {
                let route = c.need_value("route", &a["route"])?;
                Some(signals::reword(c, &route, sent, &body)?)
            }
            _ => None,
        };
        let sent = match reworded {
            Some(done) => done,
            None => crate::call(c, "integrations.send", &args)?,
        };
        let mut result = json!({"push": effect, "pull_request": sent});
        if py::truthy(&target_review) {
            c.checkpoint()?; // Preserve the recipient response even if the independent read fails.
            let handoff = confirm_review(c, &plan, &effect, &result["pull_request"])?;
            result["review_handoff"] = handoff;
        }
        return Ok(result);
    }
    Ok(effect)
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    let ident = safe(item(a, "id")?)?;
    if op == "git.connect" {
        return connect(c, a, &ident);
    }
    let r = c.need("git_remote", &ident)?;
    let action = op.split('.').nth(1).unwrap_or_default();
    let ok = py::eq(item(&r, "rev")?, item(a, "expected")?) && has(item(&r, "actions")?, action)?;
    require(ok, "denied", "")?;
    let p = c.need_value("project", item(&r, "project")?)?;
    item(&r, "repo")?;
    match op {
        "git.fetch" => fetch(c, &r, &p, &ident),
        "git.publish" => publish(c, a, &r, &p, &ident),
        _ => Err(Error::new("unknown_operation", "Try millwright --help")),
    }
}
