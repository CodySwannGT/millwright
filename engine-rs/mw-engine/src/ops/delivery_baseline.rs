//! Port of `engine/delivery_baseline.py`: observe the current source without issuing a candidate,
//! dispatch or release proof. Helper only: `delivery`, `github_actions`, `guardrails` and
//! `assurance` call it.

use super::delivery_cases;
use super::delivery_checks as checks;
use super::delivery_scope::{File, selected_files};
use super::execution;
use super::execution_firecracker::temporary_directory;
use super::publication;
use crate::py;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, now, require, uid};
use serde_json::{Map, Value, json};
use std::collections::{BTreeSet, HashSet};

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `delivery.plan(project)`, with the installed package root.
fn delivery_plan(c: &Store, project: &Value) -> Result<Value, Error> {
    super::delivery::plan(&c.root, project, None)
}

/// `delivery.inventory_controls(project, spec)`.
fn inventory_controls(project: &Value, spec: Value) -> Result<Value, Error> {
    super::delivery::inventory_controls(project, spec)
}

/// `delivery.heads(project)`.
fn heads(project: &Value) -> Result<Value, Error> {
    super::delivery::heads(project)
}

/// `delivery.source(project, pins)`: `{path: (mode, bytes)}` as owned files.
fn source(project: &Value, pins: &Value) -> Result<Vec<File>, Error> {
    super::delivery::source(project, pins)
}

/// `delivery.git(path, *args)`: decoded and stripped output.
fn git(path: &Value, args: &[&str]) -> Result<String, Error> {
    let path = path.as_str().ok_or_else(|| Error::raised("TypeError"))?;
    super::delivery::git(path, args)
}

fn item<'a>(v: &'a Value, k: &str) -> Result<&'a Value, Error> {
    py::item(v, k)
}

fn get<'a>(v: &'a Value, k: &str) -> Result<&'a Value, Error> {
    static NONE: Value = Value::Null;
    py::get(v, k, &NONE)
}

fn map(v: &Value) -> Result<&Map<String, Value>, Error> {
    v.as_object().ok_or_else(|| Error::raised("AttributeError"))
}

/// `resolve(project, pins)`.
pub fn resolve(c: &Store, project: &Value, pins: &Value) -> Result<Value, Error> {
    let spec = py::merge(
        &delivery_plan(c, project)?,
        json!({"pins": pins, "version_clients": []}),
    );
    inventory_controls(project, spec)
}

/// `observations(c, project, pins)`: the verified upstream of each pinned component, where known.
pub fn observations(c: &mut Store, project: &Value, pins: &Value) -> Result<Value, Error> {
    let mut seen = Map::new();
    for (repo, base) in map(pins)? {
        match publication::observed_base(c, project, repo, base) {
            Ok(v) => {
                seen.insert(repo.clone(), v);
            }
            // Local measurements remain useful without a verified upstream.
            Err(e) if py::is_error(&e) && e.code == "untracked_commit" => {}
            Err(e) => return Err(e),
        }
    }
    Ok(Value::Object(seen))
}

/// `[x[key] for x in items]`.
fn column(items: &Value, key: &str) -> Result<Vec<Value>, Error> {
    py::iterate(items)?
        .iter()
        .map(|x| item(x, key).cloned())
        .collect()
}

/// `checked(c, project, pins, baseline)`: read a complete independent measurement for these
/// sources and this verifier.
pub fn checked(
    c: &mut Store,
    project: &Value,
    pins: &Value,
    baseline: &Value,
) -> Result<Value, Error> {
    let Value::String(id) = baseline else {
        return Err(Error::new("upstream_baseline", ""));
    };
    let report = c.get("check_baseline", id)?.unwrap_or_else(|| json!({}));
    let resolved = resolve(c, project, pins)?;
    let plan = execution::attach(c, resolved, project, None)?;
    let ok = (|| -> Result<bool, Error> {
        let current = heads(project)?;
        if !(py::eq(pins, &current) && py::eq(&current, get(&report, "pins")?)) {
            return Ok(false);
        }
        let ok = py::eq(get(&report, "execution")?, get(&plan, "execution")?)
            && py::eq(get(&report, "project")?, item(project, "id")?)
            && py::eq(get(&report, "revision")?, item(project, "rev")?)
            && py::eq(
                get(&report, "policy")?,
                &json!(hash(item(project, "policy")?)?),
            )
            && py::eq(get(&report, "verifier")?, &json!(c.instance))
            && get(&report, "passed")? == &json!(true)
            && py::eq(
                py::get(&report, "stops", get(&report, "finding_count")?)?,
                &json!(0),
            )
            && py::truthy(item(&plan, "commands")?)
            && !(py::truthy(item(&plan, "conflicts")?)
                || py::truthy(item(&plan, "remote")?)
                || py::truthy(item(&plan, "browser")?))
            && py::eq(
                item(&report, "inputs")?,
                &json!(hash(item(&plan, "inputs")?)?),
            )
            && py::eq(item(&report, "image")?, item(&plan, "image")?)
            && py::eq(item(&report, "controls")?, item(&plan, "controls")?)
            && py::eq(
                get(&report, "preserved_assets")?,
                get(&plan, "preserved_assets")?,
            )
            && py::eq(
                &json!(column(item(&report, "tests")?, "rule")?),
                &json!(column(item(&plan, "commands")?, "id")?),
            );
        Ok(ok
            && py::eq(
                get(&report, "observations")?,
                &observations(c, project, pins)?,
            ))
    })()?;
    require(ok, "upstream_baseline", "")?;
    for test in py::iterate(item(&report, "tests")?)? {
        let ok = py::eq(item(&test, "state")?, &json!("passed"))
            && py::eq(item(&test, "rc")?, &json!(0))
            && !py::truthy(item(&test, "missing")?);
        require(ok, "upstream_baseline", "")?;
        match item(&test, "log_ref")? {
            Value::String(h) => {
                c.read_artifact(h)?;
            }
            _ => return Err(Error::raised("TypeError")),
        }
    }
    Ok(report)
}

/// `for_merge(c, project, candidate, manifest, remote, baseline)`: accept a measured upstream for
/// one protected PR. No release or landing authority.
pub fn for_merge(
    c: &mut Store,
    project: &Value,
    candidate: &Value,
    manifest: &Value,
    remote: &Value,
    baseline: &Value,
) -> Result<Value, Error> {
    let pins = item(candidate, "bases")?.clone();
    let empty = json!({});
    let history = py::get(item(manifest, "reconciliation")?, "upstream", &empty)?.clone();
    let report = checked(c, project, &pins, baseline)?;
    let seen = item(&report, "observations")?.clone();
    let repo = item(remote, "repo")?.clone();
    let ok = (|| -> Result<bool, Error> {
        if !(py::truthy(&history) || py::truthy(get(&report, "preserved_assets")?)) {
            return Ok(false);
        }
        let changed = py::iterate(item(candidate, "changed")?)?;
        for x in &changed {
            py::hashable(x)?;
        }
        py::hashable(&repo)?;
        let only = !changed.is_empty() && changed.iter().all(|x| py::eq(x, &repo));
        if !only {
            return Ok(false);
        }
        let ok = py::eq(item(&report, "policy")?, item(manifest, "policy")?)
            && py::eq(
                get(&report, "preserved_assets")?,
                get(manifest, "preserved_assets")?,
            )
            && {
                let key = repo.as_str().ok_or_else(|| Error::new(FALLBACK, "repo"))?;
                let entry = py::get(&seen, key, &empty)?;
                py::eq(get(entry, "remote")?, item(remote, "id")?)
            };
        if !ok {
            return Ok(false);
        }
        for (name, entry) in map(&history)? {
            if !py::within(&seen, &json!(name))? {
                return Ok(false);
            }
            for (k, v) in map(item(&seen, name)?)? {
                if !py::eq(item(entry, k)?, v) {
                    return Ok(false);
                }
            }
        }
        Ok(true)
    })()?;
    require(ok, "upstream_baseline", "")?;
    // The primary branch is checked through GitHub as well. Verify the other observed components too.
    publication::check_bases(c, remote, item(project, "branch")?, candidate, &seen)?;
    Ok(json!({
        "baseline": baseline, "measurement": hash(&report)?, "pins": pins,
        "policy": item(manifest, "policy")?, "previous": item(manifest, "previous")?,
        "history": history,
    }))
}

/// `confirm_heads(c, review)`: every observed source still points where it was measured.
pub fn confirm_heads(c: &mut Store, review: &Value) -> Result<(), Error> {
    for seen in map(item(review, "sources")?)?.values() {
        let remote = c.need_value("git_remote", item(seen, "remote")?)?;
        let head = publication::head(c, &remote, item(seen, "ref")?)?;
        require(py::eq(&json!(head), item(seen, "pin")?), "stale_base", "")?;
    }
    Ok(())
}

/// `archive(c, project, baseline)`: bind a source-only archive to the previous release and the
/// observed Git range.
/// `broken(project, before, pins)`: what cannot work in the files that changed since these earlier
/// revisions, and was not that way before.
fn broken(project: &Value, before: &Value, pins: &Value) -> Result<Vec<Value>, Error> {
    use super::delivery::git_fn;
    use super::delivery_inputs;
    let mut paths: HashSet<String> = HashSet::new();
    for (repo, path) in map(item(project, "mirrors")?)? {
        let args = [
            json!("diff"),
            json!("--no-renames"),
            json!("--name-only"),
            json!("-z"),
            item(before, repo)?.clone(),
            item(pins, repo)?.clone(),
            json!("--"),
        ];
        let names = git_fn(path, &args, None)?;
        for name in names.split(|b| *b == 0) {
            if !name.is_empty() {
                paths.insert(format!("{repo}/{}", delivery_inputs::path_text(name)?));
            }
        }
    }
    let policy = item(project, "policy")?;
    let files = delivery_inputs::source(project, pins, &mut git_fn, Some(&paths))?;
    let mut found = Vec::new();
    for f in py::iterate(item(&checks::scan(&files, policy)?, "findings")?)? {
        if checks::BROKEN
            .iter()
            .any(|r| item(&f, "rule").is_ok_and(|v| v == r))
        {
            found.push(f);
        }
    }
    let mut named = HashSet::new();
    for f in &found {
        named.insert(py::str(item(f, "path")?));
    }
    let there = delivery_inputs::earlier(project, before, &mut git_fn, &named)?;
    let known = py::iterate(item(&checks::scan(&there, policy)?, "findings")?)?;
    checks::stops(&files, &found, &there, &known, policy)
}

/// `names(accept)`.
pub fn names(accept: &Value) -> Result<BTreeSet<String>, Error> {
    let Value::Array(items) = accept else {
        return Err(Error::new("invalid_accept", ""));
    };
    let mut out = BTreeSet::new();
    for name in items {
        let Value::String(name) = name else {
            return Err(Error::new("invalid_accept", ""));
        };
        out.insert(name.clone());
    }
    Ok(out)
}

/// `archive(c, project, baseline, accept=())`: bind a source-only archive to the previous release
/// and the observed Git range.
///
/// Nobody checked these commits. A leftover merge mark or a file that cannot be read stops them,
/// unless the owner names it.
pub fn archive(
    c: &mut Store,
    project: &Value,
    baseline: &Value,
    accept: &BTreeSet<String>,
) -> Result<Value, Error> {
    let policy = item(project, "policy")?;
    let mut ok = !py::truthy(get(project, "preserved_assets")?)
        && !py::within(policy, &json!("remote_target"))?;
    if ok {
        for k in ["product", "remote_checks", "destinations"] {
            if py::truthy(get(policy, k)?) {
                ok = false;
                break;
            }
        }
    }
    require(ok, "local_archive_only", "")?;
    let pins = heads(project)?;
    let report = checked(c, project, &pins, baseline)?;
    let sources = item(&report, "observations")?.clone();
    let same = |a: &Value, b: &Value| -> Result<bool, Error> {
        let (a, b) = (map(a)?, map(b)?);
        Ok(a.len() == b.len() && a.keys().all(|k| b.contains_key(k)))
    };
    require(same(&sources, &pins)?, "untracked_commit", "")?;
    let empty = json!({});
    let deployment = c
        .get_value("deployment", item(project, "id")?)?
        .unwrap_or(empty);
    let previous = get(&deployment, "active")?.clone();
    let (prior, _) = super::delivery::since(c, project, &previous)?;
    require(same(&prior, &pins)?, "stale_base", "")?;
    let mut commits = Map::new();
    for (repo, path) in map(item(project, "mirrors")?)? {
        let (base, tip) = (item(&prior, repo)?, item(&pins, repo)?);
        let (Value::String(b), Value::String(t)) = (base, tip) else {
            return Err(Error::raised("TypeError"));
        };
        require(
            git(path, &["merge-base", b, t])? == *b,
            "nonlinear_release",
            repo,
        )?;
        let range = format!("{b}..{t}");
        let listed = git(path, &["rev-list", &range])?;
        let mut lines: Vec<String> = py::splitlines(&listed)
            .into_iter()
            .map(str::to_string)
            .collect();
        lines.sort();
        commits.insert(repo.clone(), json!(lines));
    }
    let wrong = broken(project, &prior, &pins)?;
    let mut open = Vec::new();
    for f in &wrong {
        if !accept.contains(&py::str(item(f, "path")?)) {
            open.push(f);
        }
    }
    let mut shown = Vec::new();
    for f in open.iter().take(5) {
        shown.push(format!(
            "{}:{} {}",
            py::str(item(f, "path")?),
            py::str(item(f, "line")?),
            py::str(item(f, "observed")?)
        ));
    }
    require(open.is_empty(), "broken_source", &shown.join("; "))?;
    let mut paths = BTreeSet::new();
    for f in &wrong {
        paths.insert(py::str(item(f, "path")?));
    }
    require(*accept == paths, "nothing_to_accept", "")?;
    let mut scope = json!({
        "project": item(project, "id")?, "revision": item(project, "rev")?, "verifier": c.instance,
        "target": "local source archive", "policy": item(&report, "policy")?, "previous": previous,
        "from_pins": prior, "pins": pins, "sources": sources, "measurement": hash(&report)?,
        "commits": commits,
    });
    if !wrong.is_empty() {
        scope["accepted"] = json!(wrong);
    }
    let approve = hash(&scope)?;
    let mut history = json!({"baseline": baseline, "approve": approve});
    if !accept.is_empty() {
        history["accept"] = json!(accept.iter().collect::<Vec<_>>());
    }
    Ok(py::merge(&scope, json!({ "history": history })))
}

/// `approved_archive(c, project, history)`.
pub fn approved_archive(c: &mut Store, project: &Value, history: &Value) -> Result<Value, Error> {
    let ok = history.as_object().is_some_and(|m| {
        let keys: HashSet<&str> = m
            .keys()
            .map(String::as_str)
            .filter(|k| *k != "accept")
            .collect();
        keys == HashSet::from(["baseline", "approve"])
    });
    require(ok, "history_changed", "")?;
    let empty = json!([]);
    let accept = names(py::get_opt(history, "accept")?.unwrap_or(&empty))?;
    let review = archive(c, project, &history["baseline"], &accept)?;
    let ok = py::eq(history, item(&review, "history")?)
        && map(item(&review, "commits")?)?.values().any(py::truthy);
    require(ok, "history_changed", "")?;
    Ok(review)
}

/// `tuple(spec.get("components") or pins)`.
fn components_key(spec: &Value, pins: &Value) -> Result<Vec<Value>, Error> {
    let none = Value::Null;
    py::iterate(py::or(py::get(spec, "components", &none)?, pins))
}

/// `execute(c, plan, policy, files, commands, pins)`: run registered commands on one source tree.
/// The caller has released the writer.
pub fn execute(
    c: &mut Store,
    plan: &Value,
    policy: &Value,
    files: &[File],
    commands: &[Value],
    pins: &Value,
) -> Result<Vec<Value>, Error> {
    let mut tests = Vec::new();
    // The temporary input is kept out of backups and candidate proof caches.
    let directory = temporary_directory(".baseline-")?;
    let outcome = (|| -> Result<(), Error> {
        let artifact = directory.join("input.tar");
        let mut previous: Option<Vec<Value>> = None;
        let mut identity = String::new();
        for spec in commands {
            let selection = selected_files(spec, plan, files)?;
            let key = components_key(spec, pins)?;
            let changed = match &previous {
                None => true,
                Some(p) => !py::eq(&json!(p), &json!(key)),
            };
            if changed {
                let body = checks::tar(&selection)?;
                std::fs::write(&artifact, &body).map_err(|e| py::os_error(&e))?;
                identity = mw_core::sha256_hex(&body);
                previous = Some(key);
            }
            let mut test = execution::run(c, plan, &artifact, policy, spec, None)?;
            delivery_cases::pin(&mut test, spec, plan, policy, &selection)?;
            let Value::Object(m) = &mut test else {
                return Err(Error::raised("AttributeError"));
            };
            m.shift_remove("argv")
                .ok_or_else(|| Error::raised("KeyError"))?;
            m.insert("artifact".into(), json!(identity));
            tests.push(test);
        }
        Ok(())
    })();
    // TemporaryDirectory's cleanup runs last; its failure replaces any earlier outcome.
    std::fs::remove_dir_all(&directory).map_err(|e| py::os_error(&e))?;
    outcome?;
    Ok(tests)
}

/// `str(plan["conflicts"][:3])`.
fn first_conflicts(plan: &Value) -> Result<String, Error> {
    match item(plan, "conflicts")? {
        Value::Array(items) => Ok(py::str(&json!(items.iter().take(3).collect::<Vec<_>>()))),
        Value::String(s) => Ok(py::slice(s, None, Some(3))),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `test["log_ref"] = c.blob(test.pop("log").encode())` for each test.
fn seal_logs(c: &Store, tests: &mut [Value]) -> Result<(), Error> {
    for test in tests {
        let Value::Object(m) = test else {
            return Err(Error::raised("AttributeError"));
        };
        let log = m
            .shift_remove("log")
            .ok_or_else(|| Error::raised("KeyError"))?;
        let Value::String(log) = log else {
            return Err(Error::raised("AttributeError"));
        };
        m.insert("log_ref".into(), json!(c.blob(log.as_bytes())?));
    }
    Ok(())
}

/// `run_at(c, project, pins, ids)`: run selected registered checks on explicit pins, such as a
/// deployed release. Issues no candidate, proof, release or baseline. The current policy defines
/// each check.
pub fn run_at(
    c: &mut Store,
    project: &Value,
    pins: &Value,
    ids: &[Value],
) -> Result<Vec<Value>, Error> {
    require(
        super::project_extend::unread(project)?.is_empty(),
        "missing_sources",
        "",
    )?;
    let resolved = resolve(c, project, pins)?;
    let plan = execution::attach(c, resolved, project, None)?;
    let message = first_conflicts(&plan)?;
    require(
        !py::truthy(item(&plan, "conflicts")?),
        "control_conflict",
        &message,
    )?;
    let mut commands = Vec::new();
    for spec in py::iterate(item(&plan, "commands")?)? {
        let id = item(&spec, "id")?;
        if ids.iter().any(|i| py::eq(i, id)) {
            commands.push(spec);
        }
    }
    let known = !commands.is_empty() && {
        let mut wanted: Vec<&Value> = Vec::new();
        for i in ids {
            py::hashable(i)?;
            if !wanted.iter().any(|x| py::eq(x, i)) {
                wanted.push(i);
            }
        }
        commands.len() == wanted.len()
    };
    require(known, "unknown_check", "")?;
    let policy = item(project, "policy")?.clone();
    c.unlock()?;
    let tests =
        source(project, pins).and_then(|files| execute(c, &plan, &policy, &files, &commands, pins));
    c.lock()?;
    let mut tests = tests?;
    let current = c.need_value("project", item(project, "id")?)?;
    let ok = py::eq(item(&current, "rev")?, item(project, "rev")?) && {
        let resolved = execution::resolve(c, &current, None)?;
        py::eq(
            resolved.as_ref().unwrap_or(&Value::Null),
            get(&plan, "execution")?,
        )
    };
    require(ok, "superseded", "")?;
    seal_logs(c, &mut tests)?;
    Ok(tests)
}

/// `measure(c, args)`: an independent measurement of the current sources, stored as a
/// `check_baseline`.
pub fn measure(c: &mut Store, args: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    let project = c.need_value("project", item(args, "project")?)?;
    require(
        super::project_extend::unread(&project)?.is_empty(),
        "missing_sources",
        "",
    )?;
    let pins = heads(&project)?;
    let policy = item(&project, "policy")?.clone();
    let resolved = resolve(c, &project, &pins)?;
    let plan = execution::attach(c, resolved, &project, None)?;
    let message = first_conflicts(&plan)?;
    require(
        !py::truthy(item(&plan, "conflicts")?),
        "control_conflict",
        &message,
    )?;
    require(
        py::truthy(item(&plan, "commands")?),
        "missing_check",
        "Register local checks first",
    )?;
    let mut report = json!({
        "project": item(&project, "id")?, "revision": item(&project, "rev")?,
        "policy": hash(&policy)?, "pins": pins, "verifier": c.instance,
        "inputs": hash(item(&plan, "inputs")?)?, "image": item(&plan, "image")?, "start": now(),
        "scope": "local checks only", "controls": item(&plan, "controls")?, "tests": [],
        "passed": false,
    });
    if let Some(choice) = plan.get("execution") {
        report["execution"] = choice.clone();
    }
    report["observations"] = observations(c, &project, &pins)?;
    if let Some(assets) = plan.get("preserved_assets") {
        report["preserved_assets"] = assets.clone();
    }
    c.unlock()?;
    let mut findings_empty = false;
    let outcome = (|| -> Result<(), Error> {
        let files = source(&project, &pins)?;
        let total: usize = files.iter().map(|(_, _, body)| body.len()).sum();
        let empty = json!({});
        let mut omitted: Vec<Value> = py::iterate(py::get(&policy, "omit_private", &empty)?)?;
        for pair in omitted.windows(2) {
            py::ordering(&pair[0], &pair[1])?;
        }
        py::sort_by_key(&mut omitted, Value::clone);
        report["files"] = json!(files.len());
        report["bytes"] = json!(total);
        report["omitted"] = json!(omitted);
        let findings = item(&checks::scan(&files, &policy)?, "findings")?.clone();
        let list = findings
            .as_array()
            .ok_or_else(|| Error::raised("TypeError"))?;
        // All of it was there before.
        let stops = checks::stops(&files, list, &files, list, &policy)?;
        report["findings"] = json!(list.iter().take(40).collect::<Vec<_>>());
        report["finding_count"] = json!(list.len());
        report["stops"] = json!(stops.len());
        findings_empty = stops.is_empty();
        if findings_empty {
            let commands = py::iterate(item(&plan, "commands")?)?;
            report["tests"] = json!(execute(c, &plan, &policy, &files, &commands, &pins)?);
        }
        Ok(())
    })();
    c.lock()?;
    outcome?;
    let current = c.need_value("project", item(&project, "id")?)?;
    let resolved = execution::resolve(c, &current, None)?;
    require(
        py::eq(
            resolved.as_ref().unwrap_or(&Value::Null),
            get(&plan, "execution")?,
        ),
        "superseded",
        "",
    )?;
    let ok = py::eq(item(&current, "rev")?, item(&project, "rev")?)
        && py::eq(&heads(&current)?, &pins)
        && py::eq(
            &observations(c, &current, &pins)?,
            item(&report, "observations")?,
        );
    require(ok, "superseded", "")?;
    let mut tests = match report["tests"].take() {
        Value::Array(items) => items,
        _ => Vec::new(),
    };
    seal_logs(c, &mut tests)?;
    let mut passed = findings_empty;
    if passed {
        for t in &tests {
            if !py::eq(item(t, "state")?, &json!("passed")) {
                passed = false;
                break;
            }
        }
    }
    report["tests"] = json!(tests);
    report["end"] = json!(now());
    report["passed"] = json!(passed);
    let id = uid();
    c.put("check_baseline", &id, report.as_object().unwrap(), None)
}
