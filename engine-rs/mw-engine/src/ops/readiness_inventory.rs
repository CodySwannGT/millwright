//! Port of `engine/readiness_inventory.py`: index-time observations of repository guidance and
//! possible access dependencies. Helper only: `knowledge` builds the observations, `capabilities`
//! and `readiness` read them, `guidance` previews pinned commits, `readiness` proposes reviewed
//! refreshes (`upgrade_request`) and `ticket_refinement` rechecks them (`refresh_problem`).
//!
//! A stored observation Rust cannot hold exactly goes to Python; these readers have no effects
//! beyond read-only Git commands on local mirrors.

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

pub fn platform_digest(root: &Path) -> Result<String, Error> {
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
        "platform": platform_digest(root)?, "repositories": {}, "references": [],
        "coverage": {"files": 0, "bytes": 0, "skipped": 0, "over_budget": 0, "omitted_locations": 0},
    }))
}

/// `d[key] += n` for an integer counter.
fn bump(d: &mut Value, key: &str, n: i64) -> Result<(), Error> {
    let current = py::item(d, key)?.clone();
    d[key] = py::add(&current, &json!(n))?;
    Ok(())
}

/// The parent folders of the integration paths, sorted.
fn parents() -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for name in guides::PATHS {
        let mut at = name;
        while let Some(i) = at.rfind('/') {
            at = &at[..i];
            if !out.iter().any(|x| x == at) {
                out.push(at.to_string());
            }
        }
    }
    out.sort();
    out
}

/// `preview(root, path, revision, files)`: the embed plan of a pinned commit, or a conflict when
/// the text snapshot cannot represent an integration path.
pub fn preview(root: &Path, path: &str, revision: &str, files: &Files) -> Result<Value, Error> {
    // The text snapshot may omit links, preserved files and binary inputs.
    // A non-directory parent would also prevent the same plan in a checkout.
    let parents = parents();
    let mut args = vec!["--no-replace-objects", "ls-tree", "-tz", revision, "--"];
    args.extend(guides::PATHS);
    args.extend(parents.iter().map(String::as_str));
    let tree = super::knowledge::run_git(Path::new(path), &args)?;
    let mut rows: Vec<&[u8]> = tree.split(|b| *b == 0).collect();
    rows.pop();
    for row in rows {
        let Some(tab) = row.iter().position(|b| *b == b'\t') else {
            return Err(Error::raised("ValueError"));
        };
        let (attrs, raw) = (&row[..tab], &row[tab + 1..]);
        let name = std::str::from_utf8(raw).map_err(|_| Error::raised("UnicodeDecodeError"))?;
        let parent = parents.iter().any(|x| x == name);
        if parent && attrs.starts_with(b"040000 tree ") {
            continue;
        }
        let guide = guides::PATHS.contains(&name);
        if guide
            && files
                .get(name)
                .is_some_and(|b| b.len() <= 1 << 20 && std::str::from_utf8(b).is_ok())
        {
            continue;
        }
        if parent || guide {
            return Ok(
                json!({"state": "conflict", "reason": "unreadable_guidance", "drift": "unknown"}),
            );
        }
    }
    guides::inspect(files, root)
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
    let result = preview(root, path, revision, files)?;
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
fn delivery_heads(p: &Value) -> Result<Value, Error> {
    super::delivery::heads(p)
}

/// `except (Error, OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError)`.
fn caught(e: &Error) -> bool {
    py::is_error(e)
        || py::raised(e, "OSError")
        || py::raised(e, "TimeoutExpired")
        || py::raised(e, "ValueError")
        || py::raised(e, "KeyError")
        || py::raised(e, "TypeError")
}

/// `re.fullmatch(r"[0-9a-f]{64}", s)`: TypeError unless `s` is a str.
fn hex64(v: &Value) -> Result<bool, Error> {
    let Value::String(s) = v else {
        return Err(Error::raised("TypeError"));
    };
    Ok(s.len() == 64 && s.bytes().all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f')))
}

/// The integration paths, each up to embed's byte limit.
const GUIDE_LIMITS: [(&str, i64); 7] = [
    (guides::PATHS[0], 1 << 20),
    (guides::PATHS[1], 1 << 20),
    (guides::PATHS[2], 1 << 20),
    (guides::PATHS[3], 1 << 20),
    (guides::PATHS[4], 1 << 20),
    (guides::PATHS[5], 1 << 20),
    (guides::PATHS[6], 1 << 20),
];

/// An upgrade changed the renderer: recheck only the fixed integration paths on the indexed
/// commits. Never refresh the saved inventory here.
fn recheck(c: &Store, p: &Value, pins: &Value) -> Result<Value, Error> {
    let mut data = start(&c.root)?;
    data["rechecked"] = json!(true);
    for (name, revision) in pins.as_object().into_iter().flatten() {
        let path = py::value::getitem(py::item(p, "mirrors")?, name)?;
        let empty = json!({});
        let assets = py::get(p, "preserved_assets", &empty)?;
        let preserved = match py::get(assets, name, &Value::Null)? {
            Value::Null => None,
            Value::Object(m) => Some(m),
            _ => return Err(Error::new(FALLBACK, "preserved assets of another type")),
        };
        // `Path(path)` and `re.fullmatch(..., ref)` refuse other types.
        let (Value::String(path), Value::String(revision)) = (path, revision) else {
            return Err(Error::raised("TypeError"));
        };
        let (_, files, skipped) = super::quality_git::snapshot_limited(
            path,
            revision,
            None,
            preserved,
            Some(&GUIDE_LIMITS),
        )?;
        let by_name: Files = files.into_iter().collect();
        inspect(&mut data, &c.root, name, path, revision, &by_name, &skipped)?;
    }
    Ok(data)
}

/// The `try` block of `_current`: `None` where it returns "stale".
fn stored(
    c: &Store,
    idx: &Value,
    p: &Value,
    for_guidance: bool,
) -> Result<Option<(Value, Value)>, Error> {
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
    if !py::eq(&pins, py::item(idx, "sources")?) || !py::eq(&pins, &delivery_heads(p)?) {
        return Ok(None);
    }
    let saved = py::item(&data, "platform")?;
    if py::eq(saved, &json!(platform_digest(&c.root)?)) {
        return Ok(Some((data, pins)));
    }
    if !for_guidance || py::truthy(py::item(p, "gaps")?) || !hex64(saved)? {
        return Ok(None);
    }
    let data = recheck(c, p, &pins)?;
    if !py::eq(&pins, &delivery_heads(p)?) {
        return Ok(None);
    }
    Ok(Some((data, pins)))
}

/// `_current(c, p, for_guidance=...)`.
pub fn current(c: &Store, p: &Value, for_guidance: bool) -> Result<(String, Value), Error> {
    let idx = c
        .get_value("index", py::item(p, "id")?)?
        .unwrap_or(json!({}));
    if !py::truthy(py::get(&idx, "readiness", &Value::Null)?) {
        return Ok(("unknown".into(), json!({})));
    }
    let (data, pins) = match stored(c, &idx, p, for_guidance) {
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
    let (mut state, data) = current(c, p, false)?;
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

/// `upgrade_request(check)`: keep project authority and workflow separate from a proposed content
/// check.
pub fn upgrade_request(check: &Value) -> Result<Map<String, Value>, Error> {
    let evidence = py::item(check, "evidence")?;
    let preview = py::item(evidence, "proposal")?;
    let name = py::item(preview, "repository")?;
    let behind = py::eq(py::item(preview, "drift")?, &json!("behind"));
    let verb = if behind { "Refresh" } else { "Review" };
    let revision = py::item(preview, "revision")?;
    let binding = py::item(evidence, "binding")?;
    let Value::String(next) = py::item(check, "next")? else {
        return Err(Error::raised("TypeError"));
    };
    let mut fields = Map::new();
    fields.insert(
        "title".into(),
        json!(format!("{verb} embedded guidance in {}", py::str(name))),
    );
    fields.insert(
        "instructions".into(),
        json!(format!(
            "Read mission.status for {} at {}. Confirm binding {} before any edits. \
             If it changed, stop and review the new preview. {next}",
            py::str(name),
            py::str(revision),
            py::str(binding)
        )),
    );
    if behind {
        // Verify the entire postimage so a refresh cannot silently drop local rules.
        let Value::Object(after) = py::item(preview, "after")? else {
            return Err(Error::raised("AttributeError"));
        };
        let mut assertions = Map::new();
        for (path, sha) in after {
            let Value::String(name) = name else {
                return Err(Error::raised("TypeError"));
            };
            let key = format!("{name}/{path}");
            assertions.insert(
                format!("Match the reviewed preview for {key}"),
                json!({"path": key, "sha256": sha, "must_change": true}),
            );
        }
        let acceptance: Vec<Value> = assertions.keys().map(|k| json!(k)).collect();
        fields.insert("acceptance".into(), Value::Array(acceptance));
        fields.insert("verification".into(), Value::Object(assertions));
        fields.insert(
            "embedded_refresh".into(),
            json!({"repository": name, "binding": binding}),
        );
    }
    Ok(fields)
}

/// `a == b` for stored values.
fn same(a: &Value, b: &Value) -> bool {
    py::eq(a, b)
}

/// `d.get(key)` on a dict.
fn opt(d: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get(d, key, &Value::Null)?.clone())
}

/// `_pending_readback(c, p, t, cand, proof)`: recognize the same pending install when its
/// original reply was lost.
fn pending_readback(
    c: &Store,
    p: &Value,
    t: &Value,
    cand: &Value,
    proof: &Value,
) -> Result<bool, Error> {
    if !same(&opt(t, "cause")?, &json!("deployment_uncertain"))
        || py::truthy(&opt(t, "attempt")?)
        || !same(&opt(t, "last_attempt")?, py::item(cand, "attempt")?)
    {
        return Ok(false);
    }
    let deployment = c
        .get_value("deployment", py::item(p, "id")?)?
        .unwrap_or(json!({}));
    let rid = opt(&deployment, "pending")?;
    if !py::truthy(&rid) {
        return Ok(false);
    }
    let release = c.get_value("release", &rid)?.unwrap_or(json!({}));
    let empty = json!({});
    let manifest = py::get(&release, "manifest", &empty)?.clone();
    let mut ok = same(&opt(&release, "state")?, &json!("installing"))
        && py::within(py::item(&release, "stages")?, &json!("staging"))?
        && !py::truthy(&opt(&release, "install_refusal")?);
    ok = ok && same(py::item(&release, "project")?, py::item(p, "id")?);
    ok = ok && same(&json!(hash(&manifest)?), &rid);
    ok = ok
        && same(
            py::item(&deployment, "sequence")?,
            &opt(&manifest, "deployment")?,
        );
    ok = ok && same(&opt(&manifest, "ticket")?, py::item(t, "id")?);
    ok = ok && same(&opt(&manifest, "candidate")?, py::item(cand, "id")?);
    ok = ok && same(&opt(&manifest, "pins")?, py::item(cand, "pins")?);
    ok = ok && same(&opt(&manifest, "run")?, py::item(proof, "run")?);
    Ok(ok)
}

/// `set(items) == {name}`.
fn only(items: &Value, name: &Value) -> Result<bool, Error> {
    let items = py::iterate(items)?;
    for x in &items {
        py::hashable(x)?;
    }
    py::hashable(name)?;
    Ok(!items.is_empty() && items.iter().all(|x| same(x, name)))
}

/// `except (Error, OSError, subprocess.TimeoutExpired)`.
fn git_caught(e: &Error) -> bool {
    py::is_error(e) || py::raised(e, "OSError") || py::raised(e, "TimeoutExpired")
}

/// `_landed_refresh(c, p, t)`: recognize only the verified change whose landing advanced the
/// mirror.
///
/// Git updates the ref before rechecking the proof and completing the PR.
/// The old preview must still guard admission, edits and initial verification.
/// A deferred landing has its file assertions checked again on the combination.
fn landed_refresh(c: &Store, p: &Value, t: &Value) -> Result<bool, Error> {
    let cid = opt(t, "candidate")?;
    let state = py::item(t, "state")?;
    if !py::truthy(&cid)
        || !one_of(
            state,
            &[
                "integrating",
                "staging",
                "integrated",
                "observing",
                "suspended",
            ],
        )
    {
        return Ok(false);
    }
    let Some(pr) = c.get_value("pr", &cid)?.filter(py::truthy) else {
        return Ok(false);
    };
    if !one_of(py::item(&pr, "state")?, &["landing", "landed"])
        || !py::truthy(&opt(&pr, "verified_run")?)
    {
        return Ok(false);
    }
    let cand = c.need_value("candidate", &cid)?;
    let proof = c.need_value("proof", &cid)?;
    let empty = json!({});
    let manifest = py::get(&proof, "manifest", &empty)?.clone();
    let name = py::item(py::item(t, "embedded_refresh")?, "repository")?.clone();
    let mut ok = same(py::item(&cand, "ticket")?, py::item(&pr, "ticket")?)
        && same(py::item(&pr, "ticket")?, py::item(t, "id")?)
        && same(py::item(t, "id")?, &opt(&manifest, "ticket")?);
    ok = ok && same(&cid, &opt(&manifest, "candidate")?);
    ok = ok
        && same(py::item(&cand, "project")?, py::item(&pr, "project")?)
        && same(py::item(&pr, "project")?, py::item(p, "id")?);
    ok = ok && only(py::item(&cand, "changed")?, &name)?;
    ok = ok
        && !same(
            py::value::getitem_value(py::item(&cand, "pins")?, &name)?,
            py::value::getitem_value(py::item(&cand, "bases")?, &name)?,
        );
    ok = ok
        && same(py::item(&cand, "pins")?, py::item(&pr, "pins")?)
        && same(py::item(&pr, "pins")?, &opt(&manifest, "pins")?);
    ok = ok && py::truthy(py::item(&proof, "passed")?);
    ok = ok && same(py::item(&proof, "run")?, py::item(&pr, "verified_run")?);
    ok = ok
        && same(
            &opt(&manifest, "acceptance")?,
            &super::ticket_refinement::fingerprint(t)?,
        );
    if !ok {
        return Ok(false);
    }
    if !is(state, "integrating") && !is(py::item(&pr, "state")?, "landed") {
        return Ok(false);
    }
    if one_of(state, &["integrating", "staging"])
        && !same(py::item(&cand, "attempt")?, &opt(t, "attempt")?)
    {
        return Ok(false);
    }
    if is(state, "suspended") && !pending_readback(c, p, t, &cand, &proof)? {
        return Ok(false);
    }
    let current = match delivery_heads(p) {
        Ok(current) => current,
        Err(e) if git_caught(&e) => return Ok(false),
        Err(e) => return Err(e),
    };
    if is(state, "integrated") && py::within(&current, &name)? {
        // A later candidate may include this deferred landing. Require its
        // ancestry here and its full preservation checks in delivery.
        let tip = py::value::getitem_value(py::item(&cand, "pins")?, &name)?;
        let mirror = py::value::getitem_value(py::item(p, "mirrors")?, &name)?;
        let head = py::value::getitem_value(&current, &name)?;
        let (Value::String(mirror), Value::String(tip_text), Value::String(head)) =
            (mirror, tip, head)
        else {
            return Err(Error::raised("TypeError"));
        };
        return match super::delivery::git(mirror, &["merge-base", tip_text.as_str(), head.as_str()])
        {
            Ok(base) => Ok(same(&json!(base), tip)),
            Err(e) if git_caught(&e) => Ok(false),
            Err(e) => Err(e),
        };
    }
    Ok(same(&current, py::item(&cand, "pins")?))
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

fn one_of(v: &Value, options: &[&str]) -> bool {
    options.iter().any(|o| is(v, o))
}

/// `set(items)` of hashable values, as a list without repeats.
fn distinct(items: &Value) -> Result<Vec<Value>, Error> {
    let mut out: Vec<Value> = Vec::new();
    for x in py::iterate(items)? {
        py::hashable(&x)?;
        if !out.iter().any(|y| same(y, &x)) {
            out.push(x);
        }
    }
    Ok(out)
}

/// `refresh_problem(c, p, t)`: recheck an enrolled refresh on admission and verification,
/// including after an upgrade.
pub fn refresh_problem(c: &Store, p: &Value, t: &Value) -> Result<Option<&'static str>, Error> {
    let target = py::item(t, "embedded_refresh")?;
    // Retiring monitoring closes pending proposals. Once the mirror advanced,
    // settlement belongs to the reviewed ticket. Its hold and authorization
    // still apply, including when it accompanies another delivery.
    if landed_refresh(c, p, t)? {
        return Ok(None);
    }
    let need = json!({"kind": "embedded"});
    let mut monitored = false;
    for m in c.all("mission")? {
        if py::truthy(py::item(&m, "active")?)
            && same(py::item(&m, "project")?, py::item(p, "id")?)
            && py::within(py::item(&m, "needs")?, &need)?
        {
            monitored = true;
            break;
        }
    }
    if !monitored {
        return Ok(Some("embedded_mission_inactive"));
    }
    // An identical preview can recur after the need was retired or resolved.
    // The new proposal is a separate episode with its own authorization.
    let mut open = false;
    for g in c.all("mission_gap")? {
        if py::truthy(py::item(&g, "active")?)
            && same(&opt(&g, "ticket")?, py::item(t, "id")?)
            && same(py::item(&g, "project")?, py::item(p, "id")?)
            && is(py::item(py::item(&g, "action")?, "kind")?, "embedded")
        {
            open = true;
            break;
        }
    }
    if !open {
        return Ok(Some("embedded_proposal_closed"));
    }
    for check in py::iterate(&embedded(c, p)?)? {
        let review = opt(py::item(&check, "evidence")?, "review")?;
        if !py::truthy(&review) || !same(py::item(&review, "embedded_refresh")?, target) {
            continue;
        }
        // A normal refinement may add criteria. It cannot discard any postimage
        // or silently extend a refresh to unrelated paths.
        let required = py::item(&review, "verification")?;
        let Value::Object(required) = required else {
            return Err(Error::raised("AttributeError"));
        };
        let acceptance = distinct(py::item(t, "acceptance")?)?;
        let empty = json!({});
        let mut changed = !required.keys().all(|k| acceptance.iter().any(|a| is(a, k)));
        if !changed {
            let verification = py::get(t, "verification", &empty)?;
            for (k, v) in required {
                let have = py::get(verification, k, &Value::Null)?;
                if !same(have, v) {
                    changed = true;
                    break;
                }
            }
        }
        if changed {
            return Ok(Some("embedded_verification_changed"));
        }
        let scope = py::item(t, "scope")?;
        if py::truthy(scope) {
            let scope = distinct(scope)?;
            let mut paths: Vec<Value> = Vec::new();
            for v in required.values() {
                let path = py::item(v, "path")?;
                py::hashable(path)?;
                if !paths.iter().any(|x| same(x, path)) {
                    paths.push(path.clone());
                }
            }
            let equal = scope.len() == paths.len()
                && scope.iter().all(|x| paths.iter().any(|y| same(x, y)));
            if !equal {
                return Ok(Some("embedded_scope_changed"));
            }
        }
        return Ok(None);
    }
    Ok(Some("stale_embedded_preview"))
}

/// `embedded(c, p)`: one check per mirror whose integration is not current.
pub fn embedded(c: &Store, p: &Value) -> Result<Value, Error> {
    let (state, index) = current(c, p, true)?;
    let mut evidence = summary(&state, &index)?;
    if py::truthy(py::get(&index, "rechecked", &Value::Null)?) {
        evidence["index"] = json!("stale");
        evidence["source"] = json!("pinned_preview");
    }
    if state != "current" {
        return Ok(
            json!([{"state": "unknown", "reason": "embedded_unknown", "owner": "agent",
            "next": "Resolve missing mirrors and refresh the project index.",
            "evidence": evidence}]),
        );
    }
    // A mission can cover several mirrors. Keep installation, upgrades and
    // conflicting edits separate so no proposal can silently expand its remit.
    let repos = evidence["repositories"]
        .as_object()
        .cloned()
        .unwrap_or_default();
    let mut names: Vec<&String> = repos.keys().collect();
    names.sort();
    let mut checks = Vec::new();
    for name in names {
        let repo = &repos[name];
        if is(py::item(repo, "state")?, "current") {
            continue;
        }
        let drift = py::item(repo, "drift")?;
        py::hashable(drift)?;
        let (status, action) = match drift.as_str() {
            Some("behind") => (
                "partial",
                "On the pinned checkout, compare embed plan with the reviewed paths and hashes. \
                 Only after authorization run embed apply --expected with that fresh plan. \
                 Preserve local text. Verify a clean second plan and submit the diff for normal \
                 review.",
            ),
            Some("customized") => (
                "blocked",
                "Review the local change with its owner. Move local rules outside the managed \
                 block or file through review. Never overwrite or auto-resolve the change.",
            ),
            Some("unmanaged") => (
                "partial",
                "Review whether to adopt the integration. No refresh is authorized.",
            ),
            Some("unknown") => (
                "blocked",
                "Inspect the receipt, missing paths and changes in ownership before planning.",
            ),
            _ => return Err(Error::raised("KeyError")),
        };
        let drift = drift.as_str().unwrap_or_default();
        let mut proposal = Map::new();
        proposal.insert("repository".into(), json!(name));
        proposal.insert("platform".into(), py::item(&index, "platform")?.clone());
        let Value::Object(fields) = repo else {
            return Err(Error::raised("TypeError"));
        };
        for (k, v) in fields {
            if proposal.contains_key(k) {
                // `dict(repository=..., platform=..., **repo)` with a repeated keyword.
                return Err(Error::raised("TypeError"));
            }
            proposal.insert(k.clone(), v.clone());
        }
        let proposal = Value::Object(proposal);
        let binding = hash(&proposal)?;
        let mut detail = evidence.clone();
        detail["state"] = py::item(repo, "state")?.clone();
        detail["repositories"] = json!({name: repo});
        detail["proposal"] = proposal;
        detail["binding"] = json!(binding);
        let mut check = json!({"state": status, "owner": "agent",
            "reason": format!("embedded_{drift}"), "next": action, "evidence": detail});
        if drift == "behind" {
            let request = upgrade_request(&check)?;
            let review: Map<String, Value> =
                request.into_iter().filter(|(k, _)| k != "title").collect();
            check["evidence"]["review"] = Value::Object(review);
        }
        checks.push(check);
    }
    if checks.is_empty() {
        return Ok(
            json!([{"state": "ready", "reason": "embedded_current", "next": "",
            "owner": "none", "evidence": evidence}]),
        );
    }
    Ok(Value::Array(checks))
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
                    platform_digest(&root()).unwrap()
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
        // Since #249 the pins are compared with the mirror heads before the platform, and a
        // project without mirrors cannot report them (KeyError, caught). `proposals_match_python`
        // reaches "stale" on real mirrors.
        assert_eq!(python[4]["ok"]["state"], json!("unknown"));
    }

    /// Run `shadow/readiness/embedded.seed.py` on the twin's home, as `shadow/run.sh` does.
    fn seed_embedded(twin: &Twin) {
        let seed = twin
            .root
            .join("engine-rs/shadow/readiness/embedded.seed.py");
        let out = twin
            .command("python3")
            .env("MW_SHADOW_SEED", "seed")
            .args(["-I", "-B"])
            .arg(twin.root.join("engine-rs/shadow/python_entry.py"))
            .arg(twin.root.join("engine"))
            .arg("--script")
            .arg(&seed)
            .arg(&twin.root)
            .output()
            .expect("python3 seed");
        assert!(
            out.status.success(),
            "seed failed: {}",
            String::from_utf8_lossy(&out.stderr)
        );
    }

    /// #249: per-mirror checks, refresh proposals, pinned previews after an upgrade and the
    /// rechecks of an enrolled refresh, compared with Python on the same home.
    #[test]
    fn proposals_match_python() {
        let twin = Twin::new();
        seed_embedded(&twin);
        let code = r#"
import delivery
import quality_git
import readiness_inventory as r
import ticket_refinement as tr
c0 = Context(home, 'r')
tickets = c0.need('fixture', 'tickets')
projects = {pid: c0.need('project', pid) for pid in ('factory', 'upgrade', 'moved', 'gapped')}
factory = projects['factory']
behind = c0.need('ticket', tickets['factory/behind'])
review = next(x for x in r.embedded(c0, factory) if x['reason'] == 'embedded_behind')['evidence']['review']
scope = sorted(v['path'] for v in review['verification'].values())
heads = delivery.heads(factory)
# A verified refresh whose landing advanced the mirror: landing and integrating, or landed and
# integrated (the deferred case checks ancestry).
land = dict(behind, state='integrating', candidate='cX', attempt='aX')
done = dict(behind, state='integrated', candidate='cY', attempt=None)
for cid, t, state in (('cX', land, 'landing'), ('cY', done, 'landed')):
    c0.put('candidate', cid, dict(id=cid, ticket=t['id'], project='factory', changed=['behind'], pins=heads,
                                  bases=dict(heads, behind='0' * 40), attempt='aX'))
    c0.put('pr', cid, dict(state=state, verified_run='r1', ticket=t['id'], project='factory', pins=heads))
    c0.put('proof', cid, dict(manifest=dict(ticket=t['id'], candidate=cid, pins=heads,
                                            acceptance=tr.fingerprint(t)), passed=True, run='r1'))
package = c0.root
c0.unlock()
c0.close()
nobody = dict(factory, id='nobody')
cases = [
    [factory, behind],
    [factory, dict(behind, scope=scope)],
    [factory, dict(behind, scope=scope + ['behind/local'])],
    [factory, dict(behind, scope=scope[:1])],
    [factory, dict(behind, verification={})],
    [factory, dict(behind, verification=dict(behind['verification'], extra=1))],
    [factory, dict(behind, acceptance=behind['acceptance'][:1])],
    [factory, dict(behind, acceptance=behind['acceptance'] + ['More'])],
    [factory, dict(behind, embedded_refresh=dict(behind['embedded_refresh'], binding='0' * 64))],
    [factory, dict(behind, id='MW-none')],
    [nobody, behind],
    [projects['upgrade'], behind],
    [factory, land],
    [factory, dict(land, state='staging')],
    [factory, dict(land, attempt='other')],
    [factory, dict(land, title='Changed after proof')],
    [factory, done],
    [factory, dict(done, state='suspended', cause='deployment_uncertain', last_attempt='aX')],
    [factory, dict(done, state='observing')],
    [nobody, land],
]
print(canonical({"cases": cases}))
for p, t in cases:
    show(r.refresh_problem, Context(home, 'r'), p, t)
    show(tr.fingerprint, t)
checks = []
for pid, p in projects.items():
    show(r.embedded, Context(home, 'r'), p)
    c1 = Context(home, 'r')
    checks += r.embedded(c1, p)
    c1.close()
for check in checks:
    show(r.upgrade_request, check)
for name, mirror in sorted(factory['mirrors'].items()):
    _, files, _ = quality_git.snapshot(mirror, heads[name])
    show(r.preview, package, mirror, heads[name], files)
show(r.discovery, Context(home, 'r'), projects['upgrade'])
"#;
        let python = twin.python(code);
        let cases = python[0]["cases"].as_array().expect("cases").clone();
        let mut at = 1;
        let mut next = || {
            at += 1;
            python[at - 1].clone()
        };
        let mut reasons = Vec::new();
        for case in &cases {
            let c = twin.store();
            let got = refresh_problem(&c, &case[0], &case[1]).map(|r| json!(r));
            let want = next();
            assert_eq!(show(got), want, "refresh_problem {case}");
            reasons.push(want["ok"].clone());
            assert_eq!(
                show(super::super::ticket_refinement::fingerprint(&case[1])),
                next(),
                "fingerprint {case}"
            );
        }
        // Every refusal and both kinds of landing are reached.
        for reason in [
            "embedded_scope_changed",
            "embedded_verification_changed",
            "embedded_proposal_closed",
            "embedded_mission_inactive",
            "stale_embedded_preview",
        ] {
            assert!(reasons.contains(&json!(reason)), "{reason}: {reasons:?}");
        }
        assert!(
            reasons[12].is_null() && reasons[16].is_null(),
            "{reasons:?}"
        );
        let mut checks = Vec::new();
        for pid in ["factory", "upgrade", "moved", "gapped"] {
            let c = twin.store();
            let p = c.need("project", pid).expect("project");
            let got = embedded(&c, &p);
            if let Ok(Value::Array(items)) = &got {
                checks.extend(items.clone());
            }
            assert_eq!(show(got), next(), "embedded {pid}");
        }
        for check in &checks {
            assert_eq!(
                show(upgrade_request(check).map(Value::Object)),
                next(),
                "upgrade_request {check}"
            );
        }
        let c = twin.store();
        let factory = c.need("project", "factory").expect("project");
        let heads = delivery_heads(&factory).expect("heads");
        let mut names: Vec<&String> = heads.as_object().expect("heads").keys().collect();
        names.sort();
        for name in names {
            let mirror = factory["mirrors"][name].as_str().expect("mirror");
            let head = heads[name].as_str().expect("head");
            let (_, files, _) =
                super::super::quality_git::snapshot(mirror, head, None, None).expect("snapshot");
            let files: Files = files.into_iter().collect();
            assert_eq!(
                show(preview(&c.root, mirror, head, &files)),
                next(),
                "preview {name}"
            );
        }
        let upgrade = c.need("project", "upgrade").expect("project");
        assert_eq!(show(discovery(&c, &upgrade)), next(), "discovery");
        assert_eq!(at, python.len());
        // The upgrade was rechecked on its pinned commit; the moved mirror is uncertain.
        let embedded_at = 1 + 2 * cases.len();
        let upgraded = &python[embedded_at + 1]["ok"][0];
        assert_eq!(upgraded["evidence"]["source"], json!("pinned_preview"));
        assert_eq!(upgraded["reason"], json!("embedded_behind"));
        assert_eq!(
            python[embedded_at + 2]["ok"][0]["reason"],
            json!("embedded_unknown")
        );
        // A moved head and a project with gaps are both stale, never rechecked.
        for i in [2, 3] {
            assert_eq!(
                python[embedded_at + i]["ok"][0]["evidence"]["index"],
                json!("stale")
            );
        }
    }

    /// #249: rebinding a proposed refresh in `ticket_refinement.amend`, compared with Python.
    #[test]
    fn refresh_amendments_match_python() {
        let twin = Twin::new();
        seed_embedded(&twin);
        let code = r#"
import copy
import ticket_refinement as tr
c0 = Context(home, 'r')
tickets = c0.need('fixture', 'tickets')
behind = c0.need('ticket', tickets['factory/behind'])
custom = c0.need('ticket', tickets['factory/customized'])
c0.close()
same = behind['embedded_refresh']
other = dict(same, binding='a' * 64)
cases = [
    [behind, {'embedded_refresh': same}],
    [behind, {'embedded_refresh': same, 'authorized': True}],
    [behind, {'embedded_refresh': other}],
    [behind, {'embedded_refresh': other, 'authorized': True}],
    [behind, {'embedded_refresh': other, 'authorized': False}],
    [behind, {'embedded_refresh': other, 'authorized': 0}],
    [dict(behind, authorized=True), {'embedded_refresh': other}],
    [dict(behind, authorized=True), {'embedded_refresh': same}],
    [behind, {'embedded_refresh': None}],
    [behind, {'embedded_refresh': 'x'}],
    [behind, {'embedded_refresh': dict(other, repository='other')}],
    [behind, {'embedded_refresh': dict(other, binding='A' * 64)}],
    [behind, {'embedded_refresh': dict(other, binding='a' * 63)}],
    [behind, {'embedded_refresh': dict(other, binding=7)}],
    [behind, {'embedded_refresh': dict(other, extra=1)}],
    [behind, {'embedded_refresh': {'repository': 'behind'}}],
    [custom, {'embedded_refresh': other}],
    [dict(behind, embedded_refresh=None), {'embedded_refresh': other}],
    [dict(behind, embedded_refresh=dict(same, repository=5)), {'embedded_refresh': dict(other, repository=5)}],
    [behind, {'embedded_refresh': other, 'scope': ['behind/AGENTS.md']}],
    [behind, {'embedded_refresh': other, 'acceptance': behind['acceptance'][:1]}],
]
print(canonical({'cases': cases}))
def amended(c, t, changes):
    t = copy.deepcopy(t)
    tr.amend(c, t, changes)
    return t
for t, changes in cases:
    show(amended, Context(home, 'r'), t, changes)
"#;
        let python = twin.python(code);
        let cases = python[0]["cases"].as_array().expect("cases").clone();
        assert_eq!(python.len(), cases.len() + 1);
        let mut outcomes = Vec::new();
        for (i, case) in cases.iter().enumerate() {
            let mut c = twin.store();
            let mut t = case[0].clone();
            let got = super::super::ticket_refinement::amend(&mut c, &mut t, &case[1]).map(|()| t);
            assert_eq!(show(got), python[i + 1], "amend {case}");
            outcomes.push(python[i + 1].clone());
        }
        for reason in ["invalid_embedded_refresh", "review_required"] {
            assert!(
                outcomes.iter().any(|o| o["error"] == json!(reason)),
                "{reason}"
            );
        }
        // A changed binding withdraws the authorization; the same binding keeps it.
        assert_eq!(outcomes[6]["ok"]["authorized"], json!(false));
        assert_eq!(outcomes[7]["ok"]["authorized"], json!(true));
    }
}
