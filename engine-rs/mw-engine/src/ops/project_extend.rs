//! `engine/project_extend.py`: add one repository to a project that is already here. Everything
//! the project knows, did and allowed stays.
//!
//! The owner sees first what will happen and approves exactly that source. What a repository of
//! its own would need is then in place: its mirror, its place in the index and its name in the
//! record. Work under way stops once and goes on by itself.

use super::Owner;
use super::{
    delivery, delivery_checks, delivery_inputs, embedded, enroll_inventory, intent, knowledge,
    quality, quality_git, scopes, workspace_storage,
};
use crate::py;
use mw_core::digest;
use mw_store::{Error, Store, now, require};
use serde_json::{Map, Value, json};
use std::collections::HashSet;
use std::path::{Path, PathBuf};

pub const OWNER: Owner = Owner {
    module: "project_extend",
    ops: &["project.extend"],
    calls: &[],
    handle,
};

const FIELDS: [&str; 7] = [
    "project", "expected", "name", "path", "source", "policy", "approve",
];
/// Versions that cannot do this find it among the gaps of the project. They start nothing in a
/// project with a gap, and that is right: its last release would not fit what they expect, and
/// one such ticket could keep them from all other work.
pub const NEWER: &str = "needs_a_newer_version";
const LANDING: [&str; 2] = ["integrating", "staging"];
/// As many as one enrollment takes.
const MOST: usize = 64;
const SHOWN: usize = 40;

fn item<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::item(v, key)
}

fn get<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    Ok(py::get_opt(v, key)?.unwrap_or(&Value::Null))
}

fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

fn dict(v: &Value) -> Result<&Map<String, Value>, Error> {
    v.as_object().ok_or_else(|| Error::raised("AttributeError"))
}

/// `str(Path(x).resolve())`.
fn resolved(x: &Value) -> Result<String, Error> {
    Ok(embedded::realpath(text(x)?)?.to_string_lossy().into_owned())
}

/// `unread(p)`: repositories of the project that could not be read, and why.
pub fn unread(p: &Value) -> Result<Map<String, Value>, Error> {
    let gaps = get(p, "gaps")?;
    if !py::truthy(gaps) {
        return Ok(Map::new());
    }
    Ok(dict(gaps)?
        .iter()
        .filter(|(_, why)| !py::eq(why, &json!(NEWER)))
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect())
}

fn sorted_keys(v: &Value) -> Result<Vec<Value>, Error> {
    let mut names: Vec<&String> = dict(v)?.keys().collect();
    names.sort();
    Ok(names.into_iter().map(|n| json!(n)).collect())
}

/// `add(c, a)`.
pub fn add(c: &mut Store, a: &Value) -> Result<Value, Error> {
    require(c.role == c.actor && c.actor == "owner", "denied", "")?;
    let given = dict(a)?;
    let mut unknown: Vec<&str> = given
        .keys()
        .map(String::as_str)
        .filter(|k| !FIELDS.contains(k))
        .collect();
    unknown.sort();
    let mut lacks: Vec<&str> = ["expected", "name", "project"]
        .into_iter()
        .filter(|k| !given.contains_key(*k))
        .collect();
    lacks.sort();
    require(
        unknown.is_empty(),
        "unexpected_arguments",
        &unknown.join(", "),
    )?;
    require(lacks.is_empty(), "missing_arguments", &lacks.join(", "))?;
    require(
        !given.contains_key("approve") || given.contains_key("path"),
        "missing_arguments",
        "path",
    )?;
    let p = c.need_value("project", &json!(knowledge::safe(item(a, "project")?)?))?;
    let name = knowledge::safe(item(a, "name")?)?;
    let path = match given.get("path") {
        Some(x) => Some(resolved(x)?),
        None => None,
    };
    let deps = get(&p, "dependencies")?;
    let sources = if py::truthy(deps) {
        get(deps, "sources")?.clone()
    } else {
        Value::Null
    };
    let source = get(a, "source")?.clone();
    require(
        !unread(&p)?.contains_key(&name),
        "source_unavailable",
        "The project knows this repository but could not read it. Use project.refresh once it \
         is there.",
    )?;
    let repos = item(&p, "repos")?;
    if dict(repos)?.contains_key(&name) {
        // The answer to the first request may have been lost.
        let same = match &path {
            None => true,
            Some(path) => {
                resolved(item(repos, &name)?)? == *path && {
                    let known = if py::truthy(&sources) {
                        get(&sources, &name)?.clone()
                    } else {
                        Value::Null
                    };
                    py::eq(&known, &source)
                }
            }
        };
        require(
            same,
            "repository_name_taken",
            "This project has another repository with this name.",
        )?;
        let empty = json!({});
        let head = py::get(item(&p, "inventory")?, &name, &empty)?;
        return Ok(json!({
            "applied": true, "already": true, "project": item(&p, "id")?, "revision": item(&p, "rev")?,
            "repository": name, "repositories": sorted_keys(repos)?,
            "head": get(head, "head")?,
        }));
    }
    require(
        py::eq(item(&p, "rev")?, item(a, "expected")?),
        "stale_revision",
        "",
    )?;
    fits(&p, &name, path.as_deref(), &source, &sources)?;
    free(c, &p)?;
    // The policy that counts from then on. A new repository can need something in it, such as the
    // name of a hook it has.
    let ruled = given.contains_key("policy");
    let then = if ruled {
        knowledge::ruled(c, &p, item(a, "policy")?)?
    } else {
        p.clone()
    };
    let mut answer = json!({
        "applied": false, "project": item(&p, "id")?, "revision": item(&p, "rev")?,
        "repository": name, "branch": item(&p, "branch")?, "repositories": sorted_keys(repos)?,
    });
    for (k, v) in effects(c, &then, &name)? {
        answer[k] = v;
    }
    let Some(path) = path else {
        return Ok(answer);
    };
    let branch = item(&p, "branch")?;
    let seen = knowledge::inspect(&json!(path), branch).map_err(|e| {
        if !py::is_error(&e) {
            return e;
        }
        Error::new(
            &e.code,
            format!(
                "There has to be a Git repository with the branch {}, like in the rest of the \
                 project.",
                py::str(branch)
            ),
        )
    })?;
    require(
        source.is_null()
            || source.is_object() && py::eq(get(&source, "commit")?, item(&seen, "head")?),
        "source_changed",
        "",
    )?;
    let stops = stumbles(c, &p, &then, &name, &seen)?;
    if !stops.is_empty() {
        let what: Vec<String> = stops.iter().map(|row| py::str(&row["what"])).collect();
        require(
            !given.contains_key("approve"),
            "would_stop_every_ticket",
            &py::slice(&what.join("; "), None, Some(600)),
        )?;
        answer["head"] = item(&seen, "head")?.clone();
        answer["stops"] = json!(stops.iter().take(SHOWN).collect::<Vec<_>>());
        answer["count"] = json!(stops.len());
        answer["effect"] = json!(
            "It cannot be added like this. Every ticket of the project works with all its \
             repositories, and each one would fail because of what `stops` lists. Change that in \
             the repository, or send the policy that allows it along."
        );
        return Ok(answer);
    }
    let mut parts = vec![
        json!(c.instance),
        json!("project.extend"),
        item(&p, "id")?.clone(),
        item(&p, "rev")?.clone(),
        json!(name),
        json!(path),
        item(&seen, "head")?.clone(),
        source.clone(),
    ];
    if ruled {
        parts.push(item(&then, "policy")?.clone());
    }
    let approval = digest(&Value::Array(parts)).map_err(|_| Error::raised("ValueError"))?;
    if !given.contains_key("approve") {
        answer["head"] = item(&seen, "head")?.clone();
        answer["approve"] = json!(approval);
        return Ok(answer);
    }
    require(
        py::eq(item(a, "approve")?, &json!(approval)),
        "approval_changed",
        "Read the preview again and approve that.",
    )?;
    unpack(c, &p)?;
    let (saved, index) = join(c, &p, &then, ruled, &name, &seen, &source)?;
    Ok(json!({
        "applied": true, "project": item(&p, "id")?, "revision": item(&saved, "rev")?,
        "repository": name, "head": item(&seen, "head")?,
        "repositories": sorted_keys(item(&saved, "repos")?)?, "index": item(&index, "rows")?,
        "tickets": answer["tickets"], "by_hand": answer["by_hand"],
    }))
}

/// `fits(p, name, path, source, sources)`: what a project cannot take in, whatever it is doing at
/// the moment.
fn fits(
    p: &Value,
    name: &str,
    path: Option<&str>,
    source: &Value,
    sources: &Value,
) -> Result<(), Error> {
    require(
        !py::truthy(item(p, "managed")?),
        "example_project",
        "The example project only has its own source.",
    )?;
    let m = dict(p)?;
    require(
        !m.contains_key("delivery_lane") && !m.contains_key("lane_review"),
        "lane_project",
        "The branch rules of this project are approved for its present repositories. It cannot \
         take in another one yet.",
    )?;
    let repos = dict(item(p, "repos")?)?;
    let folded = crate::pylib::casefold::casefold(name);
    require(
        !repos
            .keys()
            .any(|n| crate::pylib::casefold::casefold(n) == folded),
        "repository_name_taken",
        "Two names that differ only in capital letters share one folder on some machines.",
    )?;
    require(repos.len() < MOST, "too_many_repositories", "")?;
    let recorded = py::truthy(sources);
    require(
        path.is_none() || recorded == !source.is_null(),
        if recorded {
            "source_required"
        } else {
            "unexpected_source"
        },
        if recorded {
            "Use millwright enroll --add for a project that was enrolled."
        } else {
            "This project does not record where its repositories come from."
        },
    )?;
    let mut there: HashSet<String> = HashSet::new();
    for x in repos.values() {
        there.insert(resolved(x)?);
    }
    if recorded {
        for s in dict(sources)?.values() {
            for k in ["url", "path"] {
                if let Some(v) = py::get_opt(s, k)? {
                    py::hashable(v)?;
                    there.insert(py::str(v));
                }
            }
        }
    }
    let mut asked: Vec<Value> = vec![path.map_or(Value::Null, |p| json!(p))];
    for k in ["url", "path"] {
        asked.push(if source.is_null() {
            Value::Null
        } else {
            get(source, k)?.clone()
        });
    }
    let taken = asked
        .iter()
        .filter(|v| !v.is_null())
        .any(|v| v.as_str().is_some_and(|s| there.contains(s)));
    require(
        !taken,
        "repository_already_here",
        "This project has this repository under another name.",
    )
}

/// `stumbles(c, p, then, name, seen)`: what in this repository every ticket would fail on, asked
/// of the checks that judge a ticket later. They look at all repositories together, and this one
/// cannot leave the project again. Commands of the policy are not run here.
fn stumbles(
    c: &mut Store,
    p: &Value,
    then: &Value,
    name: &str,
    seen: &Value,
) -> Result<Vec<Value>, Error> {
    let root = c.root.clone();
    let home = c.home.clone();
    let conflicts = |project: &Value, pins: &Value| -> Result<Vec<Value>, Error> {
        // Hooks of the source folder are in its inventory. Its mirror, which does not exist yet,
        // has none.
        let mirrors = dict(item(p, "mirrors")?)?;
        let none: PathBuf = home
            .join("repos")
            .join(py::str(item(p, "id")?))
            .join("none");
        let mut there = Map::new();
        for k in dict(item(project, "mirrors")?)?.keys() {
            let v = mirrors
                .get(k)
                .cloned()
                .unwrap_or_else(|| json!(none.to_string_lossy()));
            there.insert(k.clone(), v);
        }
        let spec = delivery::plan(&root, &py::merge(project, json!({"mirrors": there})), None)?;
        let spec = py::merge(&spec, json!({"pins": pins, "version_clients": []}));
        let found = delivery::inventory_controls(project, spec)?;
        py::iterate(item(&found, "conflicts")?)
    };
    let heads = delivery::heads(p)?;
    let head = item(seen, "head")?.clone();
    let pins = py::merge(&heads, json!({ name: head }));
    let q = py::merge(
        then,
        json!({
            "mirrors": py::merge(item(p, "mirrors")?, json!({ name: item(seen, "path")? })),
            "inventory": py::merge(item(p, "inventory")?, json!({ name: seen })),
        }),
    );
    let read = || -> Result<Vec<(String, i64, Vec<u8>)>, Error> {
        let mut new: HashSet<String> = HashSet::new();
        delivery_inputs::entries(&q, &pins, &mut delivery::git_fn, &mut |_, row| {
            if row.1.split('/').next() == Some(name) {
                new.insert(row.1);
            }
            Ok(())
        })?;
        delivery_inputs::source(&q, &pins, &mut delivery::git_fn, Some(&new))
    };
    let files = match read() {
        Ok(files) => files,
        Err(e) if py::is_error(&e) => {
            return Ok(vec![json!({"why": e.code, "what": e.message})]);
        }
        Err(e) => return Err(e),
    };
    let before = conflicts(p, &heads)?;
    let mut found: Vec<Value> = Vec::new();
    for text in conflicts(&q, &pins)? {
        if !before.iter().any(|b| py::eq(b, &text)) {
            found.push(json!({"why": "control_conflict", "what": text}));
        }
    }
    // Mistakes it comes with are old ones for every later ticket.
    let policy = item(&q, "policy")?;
    let here = py::iterate(item(&delivery_checks::scan(&files, policy)?, "findings")?)?;
    for f in delivery_checks::stops(&files, &here, &files, &here, policy)? {
        found.push(json!({
            "why": item(&f, "rule")?,
            "what": format!("{}:{} {}", py::str(item(&f, "path")?), py::str(item(&f, "line")?),
                            py::str(item(&f, "observed")?)),
        }));
    }
    if py::truthy(item(&quality::plan(&c.root.clone(), &q, false)?, "packs")?) {
        // What the quality rules find today stays allowed, as at the first look at a project,
        // except for the protected ones.
        let body: quality::Files = files
            .iter()
            .map(|(n, _, d)| (n.clone(), d.clone()))
            .collect();
        let scanned = quality::scan(
            c,
            &q,
            &body,
            &pins,
            &pins,
            &json!("history"),
            &Value::Null,
            true,
            true,
        )?;
        for f in py::iterate(item(&scanned, "blocking")?)? {
            found.push(json!({
                "why": item(&f, "rule")?,
                "what": format!("{}:{} {}", py::str(item(&f, "path")?), py::str(item(&f, "line")?),
                                py::str(item(&f, "message")?)),
            }));
        }
    }
    Ok(found)
}

/// `free(c, p)`: a release that is on its way describes the project as it was. Changing that now
/// would leave it to a person.
fn free(c: &Store, p: &Value) -> Result<(), Error> {
    let pid = item(p, "id")?;
    let d = c.get_value("deployment", pid)?.unwrap_or_else(|| json!({}));
    let active = get(&d, "active")?;
    let pending = py::truthy(get(&d, "pending")?);
    let restoring = !pending
        && py::truthy(active)
        && py::truthy(get(&c.need_value("release", active)?, "restoring")?);
    require(
        !pending && !restoring,
        "pending_release",
        "A release is on its way. Ask again when it is through.",
    )?;
    let mut landing: Vec<String> = Vec::new();
    for t in c.all("ticket")? {
        if py::eq(item(&t, "project")?, pid)
            && LANDING
                .iter()
                .any(|s| item(&t, "state").is_ok_and(|v| v == s))
        {
            landing.push(text(item(&t, "id")?)?.to_string());
        }
    }
    landing.sort();
    let shown: Vec<&str> = landing.iter().take(20).map(String::as_str).collect();
    require(
        landing.is_empty(),
        "landing_in_progress",
        &format!("{}. Ask again when this is through.", shown.join(", ")),
    )
}

fn effects(c: &Store, p: &Value, name: &str) -> Result<Vec<(&'static str, Value)>, Error> {
    let pid = item(p, "id")?;
    let mut active = Vec::new();
    for x in c.all("attempt")? {
        if py::eq(item(&x, "state")?, &json!("active"))
            && py::eq(
                item(&c.need_value("ticket", item(&x, "ticket")?)?, "project")?,
                pid,
            )
        {
            active.push(x);
        }
    }
    let ticket = |x: &Value| -> Result<String, Error> { Ok(text(item(x, "ticket")?)?.to_string()) };
    let mut by_hand = Vec::new();
    let mut away = Vec::new();
    let mut all: Vec<String> = Vec::new();
    for x in &active {
        let local = py::eq(item(x, "worker")?, &json!("local"));
        if local && !py::truthy(get(x, "automatic")?) {
            by_hand.push(ticket(x)?);
        }
        if !local {
            away.push(ticket(x)?);
        }
        all.push(ticket(x)?);
    }
    by_hand.sort();
    away.sort();
    let mut going: Vec<String> = all
        .into_iter()
        .filter(|t| !by_hand.contains(t) && !away.contains(t))
        .collect::<std::collections::BTreeSet<_>>()
        .into_iter()
        .collect();
    going.sort();
    let mut asked = Vec::new();
    for t in c.all("ticket")? {
        if py::eq(item(&t, "project")?, pid)
            && py::truthy(get(&t, "release_request")?)
            && !["completed", "cancelled", "rejected", "superseded"]
                .iter()
                .any(|s| item(&t, "state").is_ok_and(|v| v == s))
        {
            asked.push(text(item(&t, "id")?)?.to_string());
        }
    }
    asked.sort();
    let mut small = 0;
    for w in c.all("workspace")? {
        if py::eq(item(&w, "project")?, pid)
            && py::truthy(get(&w, "storage")?)
            && !py::truthy(get(&w, "removed")?)
        {
            small += 1;
        }
    }
    let allowed = get(item(p, "policy")?, "allowed_scope")?;
    let limited =
        py::truthy(allowed) && !scopes::overlaps(&json!([format!("{name}/**")]), allowed)?;
    let mut answers = 0;
    for r in c.all("guardrail_answer")? {
        if py::eq(item(&r, "project")?, pid) {
            answers += 1;
        }
    }
    let list = |v: &[String]| v.iter().take(20).cloned().collect::<Vec<_>>().join(", ");
    let mut effect = String::from(
        "The project gets this repository. What it knows, its tickets and its releases stay. ",
    );
    if !going.is_empty() {
        effect += &format!(
            "Work on {} stops once and goes on by itself. ",
            list(&going)
        );
    }
    if !away.is_empty() {
        effect += &format!(
            "A remote worker has {}. What it did since it last saved is lost, and it goes on \
             from there. ",
            list(&away)
        );
    }
    if !by_hand.is_empty() {
        effect += &format!(
            "Somebody works on {} by hand and has to start it again. ",
            list(&by_hand)
        );
    }
    if !asked.is_empty() {
        effect += &format!(
            "The release asked for in {} has to be asked for again. ",
            list(&asked)
        );
    }
    if small > 0 {
        effect += &format!("{small} compacted folders of finished work are unpacked first. ");
    }
    effect += "What a ticket may change stays as it is. New tickets ";
    effect += if limited {
        "keep to the folders that the project allows now, so they cannot change this repository \
         yet. "
    } else {
        "can change this repository too, under the limits that hold now. "
    };
    if answers > 0 {
        effect += "Every readiness answer needs another look. ";
    }
    effect += "Nothing is published from it, and no issue list is read, before you connect them.";
    Ok(vec![
        ("tickets", json!(going)),
        ("elsewhere", json!(away)),
        ("by_hand", json!(by_hand)),
        ("releases", json!(asked)),
        ("answers", json!(answers)),
        ("open", json!(!limited)),
        ("effect", json!(effect)),
    ])
}

/// `unpack(c, p)`: an older version has no backup of the whole factory while a compacted folder
/// lacks a repository of its project.
fn unpack(c: &mut Store, p: &Value) -> Result<(), Error> {
    let pid = item(p, "id")?.clone();
    for w in c.all("workspace")? {
        if py::eq(item(&w, "project")?, &pid)
            && py::truthy(get(&w, "storage")?)
            && !py::truthy(get(&w, "removed")?)
        {
            let asked = json!({"attempt": item(&w, "id")?, "mode": "expanded"});
            let done = workspace_storage::change(c, &asked).and_then(|preview| {
                let plan = item(&preview, "plan")?.clone();
                workspace_storage::change(c, &py::merge(&asked, json!({"approve": plan})))
            });
            if let Err(e) = done {
                if !py::is_error(&e) {
                    return Err(e);
                }
                return Err(Error::new(
                    &e.code,
                    format!(
                        "The compacted folder of {} ({}) cannot be unpacked. That comes first, so \
                         that an older version can still back up the factory. {}",
                        py::str(item(&w, "ticket")?),
                        py::str(item(&w, "id")?),
                        e.message
                    ),
                ));
            }
        }
    }
    // That lets others write in between.
    require(
        py::eq(&c.need_value("project", &pid)?, p),
        "stale_revision",
        "",
    )?;
    free(c, p)
}

/// `mirror(c, p, name, path, head=None)`: copy a repository into the factory. The copy is in its
/// place only when it is whole.
pub fn mirror(
    c: &Store,
    p: &Value,
    name: &str,
    path: &str,
    head: Option<&Value>,
) -> Result<String, Error> {
    let root = c.home.join("repos").join(py::str(item(p, "id")?));
    match std::fs::create_dir(&root) {
        Err(e) if e.kind() != std::io::ErrorKind::AlreadyExists => return Err(py::os_error(&e)),
        _ => {}
    }
    let parent = root.parent().map(Path::to_path_buf).unwrap_or_default();
    if let Ok(entries) = std::fs::read_dir(&parent) {
        let mut left: Vec<PathBuf> = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| {
                p.file_name()
                    .and_then(|n| n.to_str())
                    .is_some_and(|n| n.starts_with(".join-"))
            })
            .collect();
        left.sort();
        for dir in left {
            // Only one process at a time gets here, so this one was killed.
            std::fs::remove_dir_all(&dir).map_err(|e| py::os_error(&e))?;
        }
    }
    let dest = root.join(format!("{name}.git"));
    let link = |p: &Path| {
        p.symlink_metadata()
            .is_ok_and(|m| m.file_type().is_symlink())
    };
    require(!link(&root) && !link(&dest), "existing_mirror", "")?;
    let stage = tempfile_dir(&parent)?;
    let outcome = (|| -> Result<String, Error> {
        let fresh = stage.join(dest.file_name().unwrap_or_default());
        knowledge::git(
            &stage,
            &[
                std::ffi::OsStr::new("clone"),
                std::ffi::OsStr::new("--no-local"),
                std::ffi::OsStr::new("--bare"),
                std::ffi::OsStr::new("--"),
                std::ffi::OsStr::new(path),
                fresh.as_os_str(),
            ],
        )?;
        let reference = format!("refs/heads/{}", text(item(p, "branch")?)?);
        let found = knowledge::git(
            &fresh,
            &["rev-parse", "--verify", &format!("{reference}^{{commit}}")],
        )?;
        require(
            head.is_none_or(|h| py::eq(&json!(found), h)),
            "approval_changed",
            "",
        )?;
        if dest.exists() {
            // Left by this same request when it was cut off or failed. Nothing has used it,
            // because the project never knew it.
            let url = knowledge::git(
                &dest,
                &["config", "--local", "--get-all", "remote.origin.url"],
            )?;
            require(
                url == path && !dest.join("worktrees").exists(),
                "existing_mirror",
                "",
            )?;
            std::fs::rename(&dest, stage.join("left")).map_err(|e| py::os_error(&e))?;
        }
        std::fs::rename(&fresh, &dest).map_err(|e| py::os_error(&e))?;
        Ok(dest.to_string_lossy().into_owned())
    })();
    let _ = std::fs::remove_dir_all(&stage);
    outcome
}

/// `tempfile.TemporaryDirectory(prefix=".join-", dir=parent)`: a new 0700 folder.
fn tempfile_dir(parent: &Path) -> Result<PathBuf, Error> {
    use std::os::unix::fs::DirBuilderExt;
    for _ in 0..100 {
        let name = format!(".join-{}", &mw_store::uid()[..8]);
        let path = parent.join(name);
        match std::fs::DirBuilder::new().mode(0o700).create(&path) {
            Ok(()) => return Ok(path),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(py::os_error(&e)),
        }
    }
    Err(Error::raised("FileExistsError"))
}

fn join(
    c: &mut Store,
    p: &Value,
    then: &Value,
    ruled: bool,
    name: &str,
    seen: &Value,
    source: &Value,
) -> Result<(Value, Value), Error> {
    let dest = mirror(
        c,
        p,
        name,
        text(item(seen, "path")?)?,
        Some(item(seen, "head")?),
    )?;
    let empty = json!({});
    let mut record = py::merge(
        then,
        json!({
            "repos": py::merge(item(p, "repos")?, json!({ name: item(seen, "path")? })),
            "mirrors": py::merge(item(p, "mirrors")?, json!({ name: dest })),
            "inventory": py::merge(item(p, "inventory")?, json!({ name: seen })),
            "gaps": py::merge(item(p, "gaps")?, json!({ name: NEWER })),
            "joined": py::merge(py::get(p, "joined", &empty)?,
                                json!({ name: {"head": item(seen, "head")?, "at": now()} })),
        }),
    );
    if !source.is_null() {
        let deps = item(p, "dependencies")?;
        let sources = py::merge(item(deps, "sources")?, json!({ name: source }));
        record["dependencies"] = py::merge(deps, json!({"sources": sources}));
        if dict(deps)?.contains_key("relationships") {
            let found = relationships(&record)?;
            record["dependencies"]["relationships"] = found;
        }
    }
    let pid = text(item(p, "id")?)?.to_string();
    // A stored revision is always a whole number.
    let rev = item(p, "rev")?
        .as_i64()
        .ok_or_else(|| Error::raised("TypeError"))?;
    let saved = c.put("project", &pid, dict(&record)?, Some(rev))?;
    if ruled {
        knowledge::index_links(c, &saved)?;
    }
    let mut rules: Vec<Value> = Vec::new();
    for policy in [item(p, "policy")?, item(&saved, "policy")?] {
        let intents = py::get(policy, "intent", &empty)?;
        for r in py::iterate(intents)? {
            if !rules.iter().any(|x| py::eq(x, &r)) {
                rules.push(r);
            }
        }
    }
    intent::reconcile(c, &saved, Some(&rules))?;
    let index = knowledge::index(c, &saved)?;
    // Its page is no part of the store, so it comes last.
    knowledge::curate(c, "project", &saved, None)?;
    Ok((saved, index))
}

/// `relationships(p)`: which repository uses a package of which other one. A new one can be the
/// missing half of several.
fn relationships(p: &Value) -> Result<Value, Error> {
    let names: Vec<&str> = enroll_inventory::FILES.iter().map(|(f, _)| *f).collect();
    let branch = text(item(p, "branch")?)?;
    let empty = json!({});
    let preserved = py::get(p, "preserved_assets", &empty)?;
    let mut manifests = Vec::new();
    for (name, mirror) in dict(item(p, "mirrors")?)? {
        let keep = py::get_opt(preserved, name)?.and_then(Value::as_object);
        let (_, files, _) = quality_git::snapshot(
            text(mirror)?,
            &format!("refs/heads/{branch}"),
            Some(&names),
            keep,
        )?;
        manifests.push((name.clone(), files));
    }
    Ok(enroll_inventory::relationships(&manifests))
}

pub fn handle(c: &mut Store, _op: &str, a: &Value) -> Result<Value, Error> {
    add(c, a)
}
