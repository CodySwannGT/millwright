//! Port of `engine/delivery.py`: Git CAS, protected build/verification, progressive release and
//! recovery. Owner of the `DELIVERY` operations except `DELIVERY_ENVIRONMENT`, which
//! `delivery_environment` owns (Python's `handle` forwards them there).
//!
//! Elapsed times (`prepare_seconds`, `check.edit`'s `elapsed`, a check's `seconds`) use the
//! monotonic clock, as Python's `time.monotonic()`; shadow builds read 0.0 for them.
//! `release.gateway` starts `delivery_gateway.py` with the `python3` on PATH, which is the
//! interpreter `millwright` serves the engine with (`sys.executable`), as `quality_packs` does.
//! `remote` sends the receiver's requests as `urllib` does, over `ureq` (PORTING.md "HTTPS client").

use super::Owner;
use super::delivery_checks as checks;
use super::delivery_inputs;
use super::delivery_rollout as rollout;
use crate::py;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, now, require, uid};
use serde_json::{Map, Value, json};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::ffi::OsString;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::LazyLock;
use std::time::{Duration, Instant};

pub const OWNER: Owner = Owner {
    module: "delivery",
    ops: &[
        "git.prepare",
        "git.commit",
        "git.land",
        "git.pr",
        "git.prune",
        "check.baseline",
        "check.plan",
        "check.edit",
        "check.run",
        "check.exception",
        "check.show",
        "release.history",
        "release.request",
        "release.run",
        "check.post_deploy",
        "release.observe",
        "release.rollback",
        "release.cancel_unsent",
        "release.list",
        "release.readback",
        "release.reconcile",
        "release.preview",
        "release.gateway",
        "release.revoke",
        "release.entitle",
        "release.stop",
        "release.correct",
        "notes.feed",
        "notes.publish",
        "notes.compensate",
        "notes.draft",
        "schema.evolve",
    ],
    calls: &[],
    handle,
};

/// `delivery_readiness.CONTROL` and `FAILURE`.
const READINESS_CONTROL: &str = super::delivery_readiness::CONTROL;
const READINESS_FAILURE: &str = super::delivery_readiness::FAILURE;
/// `code_review.OPERATION` (`review_protocol.OPERATION`).
const REVIEW_OPERATION: &str = super::review_protocol::OPERATION;
/// `ticket_refinement.RELEASE`.
const REFINEMENT_RELEASE: &str = super::ticket_refinement::RELEASE;

const GIT: [&str; 13] = [
    "git",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "user.name=Millwright",
    "-c",
    "user.email=worker@localhost",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "protocol.allow=never",
];

// ---- Python semantics used throughout.

fn hashed(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn canon(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::item(d, key)
}

/// `d.get(key)`.
fn get<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::get(d, key, &Value::Null)
}

/// `d.get(key, default)`, owning the result.
fn get_or(d: &Value, key: &str, default: Value) -> Result<Value, Error> {
    match d {
        Value::Object(m) => Ok(m.get(key).cloned().unwrap_or(default)),
        _ => Err(Error::raised("AttributeError")),
    }
}

/// A Python `str` where Python would use it as text (concatenation, paths, subprocess arguments).
fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

fn one_of(v: &Value, options: &[&str]) -> bool {
    options.iter().any(|o| is(v, o))
}

fn dict(v: &Value) -> Result<&Map<String, Value>, Error> {
    v.as_object().ok_or_else(|| Error::raised("AttributeError"))
}

fn truthy(v: &Value) -> bool {
    py::truthy(v)
}

/// `key in d` for a dict (or any container Python would search).
fn has(d: &Value, key: &str) -> Result<bool, Error> {
    py::within(d, &json!(key))
}

/// `require(cond, code, message)` with a message taken from a Python value (`str(message)`, or the
/// code when the message is falsy).
fn require_v(cond: bool, code: &str, message: &Value) -> Result<(), Error> {
    if cond {
        return Ok(());
    }
    let text = if truthy(message) {
        py::str(message)
    } else {
        String::new()
    };
    Err(Error::new(code, text))
}

/// A record ID as Python's Context stores it. Non-text IDs never occur in these records.
fn record_id(id: &Value) -> Result<String, Error> {
    match id {
        Value::String(s) => Ok(s.clone()),
        _ => Err(Error::new(FALLBACK, "non-text record id")),
    }
}

/// `c.put(kind, id, data, expected)`, with Python's `rev == expected` for any expected value.
fn put(c: &Store, kind: &str, id: &Value, data: Value, expected: &Value) -> Result<Value, Error> {
    let Value::Object(map) = data else {
        return Err(Error::raised("TypeError"));
    };
    let id = record_id(id)?;
    if expected.is_null() {
        return c.put(kind, &id, &map, None);
    }
    require(c.in_transaction(), "unlocked", "")?;
    let rev = c
        .get(kind, &id)?
        .and_then(|v| v.get("rev").cloned())
        .unwrap_or(json!(0));
    require(
        py::eq(&rev, expected),
        "stale_revision",
        &format!("{kind} {id} at {}", py::str(&rev)),
    )?;
    c.put(kind, &id, &map, None)
}

/// `c.get(kind, id, {})`.
fn get_record(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    Ok(c.get_value(kind, id)?.unwrap_or_else(|| json!({})))
}

/// `c.read(ref)`.
fn read_ref(c: &Store, reference: &Value) -> Result<Vec<u8>, Error> {
    c.read_artifact(text(reference)?)
}

/// `dict(base, **updates)`.
fn with(base: &Value, updates: Value) -> Value {
    py::merge(base, updates)
}

/// `{k: v for k, v in d.items() if k != key}` / `d.pop(key)` on a copy.
fn without(base: &Value, keys: &[&str]) -> Value {
    let mut m = base.as_object().cloned().unwrap_or_default();
    for k in keys {
        m.shift_remove(*k);
    }
    Value::Object(m)
}

/// Python `==` between JSON values.
fn same(a: &Value, b: &Value) -> bool {
    py::eq(a, b)
}

/// `time.monotonic()`: seconds on a clock that never goes back.
fn monotonic() -> f64 {
    // Shadow builds pin elapsed times to 0.0, as engine-rs/shadow/python_entry.py does for
    // `delivery`'s `time.monotonic`: they are never reproducible.
    if mw_store::shadow_clock().is_some() {
        return 0.0;
    }
    static START: LazyLock<Instant> = LazyLock::new(Instant::now);
    START.elapsed().as_secs_f64()
}

/// `a < b` for Python values.
fn lt(a: &Value, b: &Value) -> Result<bool, Error> {
    py::lt(a, b)
}

fn os_err(e: &std::io::Error) -> Error {
    py::os_error(e)
}

/// `Path.read_bytes()`.
fn read_bytes(path: &Path) -> Result<Vec<u8>, Error> {
    std::fs::read(path).map_err(|e| os_err(&e))
}

fn is_symlink(path: &Path) -> bool {
    std::fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_symlink())
}

fn is_file(path: &Path) -> bool {
    std::fs::metadata(path).is_ok_and(|m| m.is_file())
}

fn is_dir(path: &Path) -> bool {
    std::fs::metadata(path).is_ok_and(|m| m.is_dir())
}

fn exists(path: &Path) -> bool {
    std::fs::metadata(path).is_ok()
}

fn path_text(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

/// `str` keys of a dict, in order.
fn keys(d: &Value) -> Result<Vec<String>, Error> {
    Ok(dict(d)?.keys().cloned().collect())
}

/// `list(x)` of a stored list.
fn list(v: &Value) -> Result<Vec<Value>, Error> {
    py::iterate(v)
}

/// `re.escape(s)` for a str.
pub(crate) fn re_escape(s: &str) -> String {
    let mut out = String::new();
    for ch in s.chars() {
        if "()[]{}?*+-|^$\\.&~# \t\n\r\u{b}\u{c}".contains(ch) {
            out.push('\\');
        }
        out.push(ch);
    }
    out
}

/// `tempfile.TemporaryDirectory(dir=...)`: a private folder removed on drop.
struct TempDir(PathBuf);

impl TempDir {
    fn new(parent: Option<&Path>) -> Result<TempDir, Error> {
        let base = match parent {
            Some(p) => p.to_path_buf(),
            None => checks::gettempdir()?,
        };
        for _ in 0..100 {
            // Python's tempfile draws its own random names, never `core.uid`, so a shadow's IDs
            // stay in step.
            let mut bytes = [0u8; 4];
            std::fs::File::open("/dev/urandom")
                .and_then(|mut f| std::io::Read::read_exact(&mut f, &mut bytes))
                .map_err(|e| os_err(&e))?;
            let name: String = bytes.iter().map(|b| format!("{b:02x}")).collect();
            let path = base.join(format!("tmp{name}"));
            let mut builder = std::fs::DirBuilder::new();
            std::os::unix::fs::DirBuilderExt::mode(&mut builder, 0o700);
            match builder.create(&path) {
                Ok(()) => return Ok(TempDir(path)),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(os_err(&e)),
            }
        }
        Err(Error::raised("FileExistsError"))
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

// ---- Git.

/// `safe(s)`: a name that is safe in paths and branch names.
pub fn safe(s: &Value) -> Result<String, Error> {
    let s = text(s)?;
    let ok = !s.is_empty()
        && s.chars().count() <= 100
        && s.as_bytes()[0].is_ascii_alphanumeric()
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'.' || b == b'-');
    require(ok && !s.contains(".."), "bad_name", s)?;
    Ok(s.to_string())
}

/// `git(repo, *args, binary=True, data=data)`: Git's stdout bytes.
pub fn git_bytes(repo: &str, args: &[&str], data: Option<&[u8]>) -> Result<Vec<u8>, Error> {
    let search = std::env::var_os("PATH").ok_or_else(|| Error::raised("KeyError"))?;
    if repo.contains('\0') || args.iter().any(|a| a.contains('\0')) {
        return Err(Error::raised("ValueError"));
    }
    let mut command = Command::new(GIT[0]);
    command
        .args(&GIT[1..])
        .args(["--no-replace-objects", "-C", repo])
        .args(args)
        .env_clear()
        .env("PATH", search)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("LC_ALL", "C")
        .stdin(if data.is_some() {
            Stdio::piped()
        } else {
            Stdio::inherit()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    // Shadow builds only: commit dates follow the comparison clock, as
    // `engine-rs/shadow/python_entry.py` makes Python's.
    if let Some(clock) = mw_store::shadow_clock() {
        let stamp = format!("@{clock} +0000");
        command
            .env("GIT_AUTHOR_DATE", &stamp)
            .env("GIT_COMMITTER_DATE", &stamp);
    }
    let mut child = command.spawn().map_err(|e| os_err(&e))?;
    let writer = match (data, child.stdin.take()) {
        (Some(d), Some(mut stdin)) => {
            let d = d.to_vec();
            Some(std::thread::spawn(move || {
                let _ = stdin.write_all(&d);
            }))
        }
        _ => None,
    };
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
        b
    });
    let deadline = Instant::now() + Duration::from_secs(45);
    let status = loop {
        match child.try_wait().map_err(|e| os_err(&e))? {
            Some(status) => break status,
            None if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(Error::raised("TimeoutExpired"));
            }
            None => std::thread::sleep(Duration::from_millis(2)),
        }
    };
    if let Some(w) = writer {
        let _ = w.join();
    }
    let stdout = reader.join().unwrap_or_default();
    let stderr = drain.join().unwrap_or_default();
    if !status.success() {
        let message = String::from_utf8_lossy(&stderr);
        return Err(Error::new(
            "git_failed",
            py::slice(&message, Some(-500), None),
        ));
    }
    Ok(stdout)
}

/// `git(repo, *args)`: stdout decoded strictly and stripped.
pub fn git(repo: &str, args: &[&str]) -> Result<String, Error> {
    let out = git_bytes(repo, args, None)?;
    Ok(py::strip(py::decode(&out)?).to_string())
}

/// `git` as `delivery_inputs` and other helpers receive it.
pub fn git_fn(root: &Value, args: &[Value], data: Option<&[u8]>) -> Result<Vec<u8>, Error> {
    let root = text(root)?;
    let args = args
        .iter()
        .map(text)
        .collect::<Result<Vec<&str>, Error>>()?;
    git_bytes(root, &args, data)
}

/// `mirrors(project)`.
fn mirrors(project: &Value) -> Result<&Value, Error> {
    item(project, "mirrors")
}

/// `mirrors(project).items()`, with text paths.
fn mirror_items(project: &Value) -> Result<Vec<(String, Value)>, Error> {
    Ok(dict(mirrors(project)?)?
        .iter()
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect())
}

/// `heads(project)`: each mirror's trunk commit.
pub fn heads(project: &Value) -> Result<Value, Error> {
    let mut out = Map::new();
    let items = mirror_items(project)?;
    for (n, path) in items {
        let branch = text(item(project, "branch")?)?;
        let head = git(
            text(&path)?,
            &["rev-parse", &format!("refs/heads/{branch}")],
        )?;
        out.insert(n, json!(head));
    }
    Ok(Value::Object(out))
}

/// `source(project, pins)`: pinned file bytes by `repo/path`, as `{name: (mode, bytes)}`.
pub fn source(project: &Value, pins: &Value) -> Result<Vec<(String, i64, Vec<u8>)>, Error> {
    delivery_inputs::source(project, pins, &mut git_fn, None)
}

/// `inherited(p, files, scan, bases, policy)`: take what was there before out of the findings of
/// this scan, and return it.
pub fn inherited(
    p: &Value,
    files: &checks::Artifact,
    scan: &mut Value,
    bases: &Value,
    policy: &Value,
) -> Result<Vec<Value>, Error> {
    let found = list(item(scan, "findings")?)?;
    if found.is_empty() {
        return Ok(Vec::new());
    }
    let mut include = HashSet::new();
    for f in &found {
        include.insert(text(item(f, "path")?)?.to_string());
    }
    let before = delivery_inputs::source(p, bases, &mut git_fn, Some(&include))?;
    let known = list(item(&checks::scan(&before, policy)?, "findings")?)?;
    let old = checks::stopping(files, &found, &before, &known, policy)?;
    let mut stops = Vec::new();
    let mut was = Vec::new();
    for (f, o) in found.into_iter().zip(old) {
        if o {
            was.push(f);
        } else {
            stops.push(f);
        }
    }
    scan["findings"] = json!(stops);
    Ok(was)
}

/// `guard(c, ticket, attempt)`.
pub fn guard(c: &mut Store, ticket: &Value, attempt: &Value) -> Result<Value, Error> {
    let t = c.need_value("ticket", ticket)?;
    require(
        !is(item(&t, "role")?, "evaluation"),
        "protected_evaluation",
        "",
    )?;
    require(same(get(&t, "attempt")?, attempt), "stale_attempt", "")?;
    work_current(c, ticket)?;
    Ok(t)
}

/// `check_transfer_size(sizes)`: canonical file-map bytes without reading or encoding the blobs.
fn check_transfer_size(sizes: &[(String, i64)]) -> Result<(), Error> {
    let mut size: i64 = 2;
    for (index, (name, length)) in sizes.iter().enumerate() {
        size += i64::from(index > 0)
            + canon(&json!(name))?.chars().count() as i64
            + 3
            + 4 * py::floordiv(length + 2, 3);
    }
    require(size < 12 << 20, "transfer_limit", "")
}

fn prepare(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let attempt = safe(item(a, "attempt")?)?;
    let attempt_v = json!(attempt);
    let t = guard(c, item(a, "ticket")?, &attempt_v)?;
    require(!truthy(get(&t, "release_request")?), "pinned_release", "")?;
    let p = c.need_value("project", item(&t, "project")?)?;
    if let Some(existing) = c.get("workspace", &attempt)? {
        require(
            same(item(&existing, "ticket")?, item(&t, "id")?)
                && !truthy(get(&existing, "removed")?),
            "wrong_workspace",
            "",
        )?;
        return Ok(existing);
    }
    let started = monotonic();
    let below = super::delivery_stack::base(c, &t, &attempt_v)?;
    let bases = match &below {
        Some(on) => item(&c.need_value("candidate", on)?, "pins")?.clone(),
        None => heads(&p)?,
    };
    let chunked = has(a, "chunk_limit")?;
    if c.role == "worker" && !truthy(get(&t, "checkpoint")?) {
        // A rejected pull rolls back SQLite, but cannot roll back a Git worktree.
        // Use the checkout's exact pins and exclusions. A restored draft may
        // replace any file, so it still relies on the final worker payload check.
        if chunked {
            let reservation = c.need("reservation", &attempt)?;
            let storage = item(item(&reservation, "limits")?, "storage")?.clone();
            worker_chunks_preflight(&p, &bases, item(a, "chunk_limit")?, &storage)?;
        } else {
            let mut sizes = Vec::new();
            delivery_inputs::entries(&p, &bases, &mut git_fn, &mut |_, row| {
                sizes.push((row.1, row.4));
                Ok(())
            })?;
            check_transfer_size(&sizes)?;
        }
    } else {
        // Local and restored workspaces skip transfer preflight. Check every
        // repository before creating the first worktree, including on macOS.
        for (name, root) in mirror_items(&p)? {
            delivery_inputs::paths(&root, item(&bases, &name)?, &mut git_fn)?;
        }
    }
    let root = c.home.join("workspaces").join(&attempt);
    std::fs::create_dir_all(&root).map_err(|e| os_err(&e))?;
    let branch = format!("agent/{}-{attempt}", safe(item(&t, "id")?)?);
    let mut limit = json!(delivery_inputs::limits(item(&p, "policy")?)?.0);
    if c.role == "worker" && chunked {
        // Preserve the intersection on return, including the controller's
        // independent application of a patch from any compatible client.
        let chunk = item(a, "chunk_limit")?;
        if lt(chunk, &limit)? {
            limit = chunk.clone();
        }
    }
    let mut folders = Vec::new();
    for name in keys(mirrors(&p)?)? {
        let folder = root.join(safe(&json!(name))?);
        folders.push((name, folder));
    }
    for (_, folder) in &folders {
        require(!exists(folder), "recover_workspace", &path_text(folder))?;
    }
    delivery_inputs::checkout(&p, &bases, &branch, &folders, &mut git_fn)?;
    let (mut paths, mut metadata) = (Map::new(), Map::new());
    for (name, folder) in &folders {
        paths.insert(name.clone(), json!(path_text(folder)));
        metadata.insert(
            name.clone(),
            json!(sha256_hex(&read_bytes(&folder.join(".git"))?)),
        );
    }
    let paths = Value::Object(paths);
    super::economy::check_storage(c, &attempt, &paths)?;
    put(
        c,
        "workspace",
        &attempt_v,
        {
            let mut w = json!({
                "paths": paths, "source_limit": limit, "prepare_seconds": monotonic() - started,
                "ticket": item(&t, "id")?, "project": item(&p, "id")?, "branch": branch,
                "bases": bases,
            });
            if let Some(on) = below {
                w["on"] = on;
            }
            w["metadata"] = Value::Object(metadata);
            w["created"] = json!(now());
            w
        },
        &Value::Null,
    )
}

/// `prune_plan(c, w)`: preflight all repositories, including a branch left after checkout removal.
/// The intent digest and, per repository, its mirror and linked worktree path.
type PrunePlan = (String, Vec<(String, Option<String>)>);

fn prune_plan(c: &mut Store, w: &Value) -> Result<PrunePlan, Error> {
    let paths = item(w, "paths")?;
    let mut present = Map::new();
    for (n, path) in dict(paths)? {
        if std::fs::symlink_metadata(py::path_arg(text(path)?)?).is_ok() {
            present.insert(n.clone(), path.clone());
        }
    }
    let present = Value::Object(present);
    require(
        same(&present, paths) || truthy(get(w, "pruning")?),
        "workspace_changed",
        "",
    )?;
    validate(&with(w, json!({"paths": present})), None)?;
    let candidate = get(w, "candidate")?.clone();
    let landed = truthy(&candidate) && {
        let pr = get_record(c, "pr", &candidate)?;
        is(get(&pr, "state")?, "landed")
    };
    require(landed, "unmerged", "")?;
    workspace_storage_settled(c, w)?;
    let project = c.need_value("project", item(w, "project")?)?;
    let pins = item(&c.need_value("candidate", &candidate)?, "pins")?.clone();
    let names = |v: &Value| -> Result<BTreeSet<String>, Error> {
        Ok(py::iterate(v)?.iter().map(py::str).collect::<BTreeSet<_>>())
    };
    require(
        names(&pins)? == names(paths)?
            && names(paths)? == names(&Value::Object(delivery_inputs::spoken(&project, &pins)?))?,
        "workspace_changed",
        "",
    )?;
    // A restored controller relocates the checkout links. Validate those afresh above.
    let intent = hashed(&json!([
        item(w, "id")?,
        item(w, "project")?,
        candidate,
        pins,
        item(w, "branch")?
    ]))?;
    let pruning = get_or(w, "pruning", json!(intent))?;
    require(is(&pruning, &intent), "workspace_changed", "")?;
    let trunks = heads(&project)?;
    let branch = text(item(w, "branch")?)?.to_string();
    let mut plan = Vec::new();
    for (n, path) in dict(paths)? {
        let mirror = text(item(mirrors(&project)?, n)?)?.to_string();
        let listing = git_bytes(&mirror, &["worktree", "list", "--porcelain", "-z"], None)?;
        let records: Vec<Vec<&[u8]>> = split_bytes(&listing, b"\0\0")
            .into_iter()
            .filter(|r| !r.is_empty())
            .map(|r| r.split(|b| *b == 0).collect())
            .collect();
        let path_s = text(path)?;
        let mut target = b"worktree ".to_vec();
        target.extend_from_slice(path_s.as_bytes());
        let mut reference = b"branch refs/heads/".to_vec();
        reference.extend_from_slice(branch.as_bytes());
        let linked: Vec<&Vec<&[u8]>> = records
            .iter()
            .filter(|r| r.contains(&target.as_slice()) || r.contains(&reference.as_slice()))
            .collect();
        let tip = git(
            &mirror,
            &["branch", "--list", "--format=%(objectname)", &branch],
        )?;
        if present.as_object().is_some_and(|m| m.contains_key(n)) {
            require(
                linked.len() == 1
                    && linked[0].contains(&target.as_slice())
                    && linked[0].contains(&reference.as_slice()),
                "workspace_changed",
                "",
            )?;
            require(
                !linked[0].iter().any(|f| f.starts_with(b"locked")),
                "workspace_busy",
                "",
            )?;
            require(
                git(path_s, &["status", "--porcelain", "--ignored"])?.is_empty(),
                "at_risk",
                "",
            )?;
        } else {
            // Only a recorded prune may have already retired this exact worktree.
            require(linked.is_empty(), "workspace_changed", "")?;
            if tip.is_empty() {
                continue;
            }
        }
        require(
            git(
                &mirror,
                &["for-each-ref", "--format=%(refname)", "refs/stash"],
            )?
            .is_empty(),
            "at_risk",
            "",
        )?;
        let safe_tip = is(item(&pins, n)?, &tip)
            && git(&mirror, &["merge-base", text(item(&trunks, n)?)?, &tip])? == tip;
        require(safe_tip, "at_risk", "")?;
        let here = present
            .get(n)
            .map(|v| text(v).map(str::to_string))
            .transpose()?;
        plan.push((mirror, here));
    }
    Ok((intent, plan))
}

/// `bytes.split(sep)`.
fn split_bytes<'a>(data: &'a [u8], sep: &[u8]) -> Vec<&'a [u8]> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut i = 0;
    while i + sep.len() <= data.len() {
        if &data[i..i + sep.len()] == sep {
            out.push(&data[start..i]);
            i += sep.len();
            start = i;
        } else {
            i += 1;
        }
    }
    out.push(&data[start..]);
    out
}

fn prune(c: &mut Store, attempt: &Value) -> Result<Value, Error> {
    let (w, plan) = loop {
        let w = c.need_value("workspace", attempt)?;
        if truthy(get(&w, "removed")?) {
            return Ok(w);
        }
        let (intent, plan) = prune_plan(c, &w)?;
        if truthy(get(&w, "pruning")?) {
            break (w, plan);
        }
        // Record intent before the first removal and recheck after releasing the writer lock.
        put(
            c,
            "workspace",
            attempt,
            with(&w, json!({"pruning": intent})),
            item(&w, "rev")?,
        )?;
        c.checkpoint()?;
    };
    let branch = text(item(&w, "branch")?)?.to_string();
    for (mirror, path) in &plan {
        if let Some(path) = path.as_deref().filter(|p| !p.is_empty()) {
            git(mirror, &["worktree", "remove", path])?;
        }
        git(mirror, &["branch", "-d", &branch])?;
    }
    let mut w = w;
    if dict(&w)?.contains_key("pruning") {
        w.as_object_mut().expect("dict").shift_remove("pruning");
    } else {
        return Err(Error::raised("KeyError"));
    }
    let rev = item(&w, "rev")?.clone();
    put(
        c,
        "workspace",
        attempt,
        with(&w, json!({"removed": true})),
        &rev,
    )
}

/// `changed_paths(base, root)`.
fn changed_paths(base: &str, root: &str) -> Result<Vec<String>, Error> {
    let out = git_bytes(
        root,
        &[
            "diff",
            "--cached",
            "--name-only",
            "--no-renames",
            "-z",
            base,
            "--",
        ],
        None,
    )?;
    let text = delivery_inputs::path_text(&out)?;
    let mut parts: Vec<String> = text.split('\0').map(str::to_string).collect();
    parts.pop();
    Ok(parts)
}

/// `validate(w, pins=None)`.
pub fn validate(w: &Value, pins: Option<&Value>) -> Result<(), Error> {
    require(!truthy(get(w, "storage")?), "workspace_compact", "")?;
    let branch = item(w, "branch")?;
    for (n, path) in dict(item(w, "paths")?)? {
        let path_s = text(path)?;
        let root = Path::new(py::path_arg(path_s)?);
        let gitfile = root.join(".git");
        let ok = !is_symlink(root)
            && is_file(&gitfile)
            && !is_symlink(&gitfile)
            && same(
                &json!(sha256_hex(&read_bytes(&gitfile)?)),
                item(item(w, "metadata")?, n)?,
            );
        require(ok, "workspace_changed", "")?;
        let Some(pins) = pins else {
            let current = git(path_s, &["branch", "--show-current"])?;
            require(same(&json!(current), branch), "branch_changed", "")?;
            continue;
        };
        // Backup also validates workspaces. A status refresh can write the
        // linked index after backup has recorded its file generations.
        let raw = git_bytes(
            path_s,
            &[
                "--no-optional-locks",
                "status",
                "--porcelain=v2",
                "--branch",
                "--no-ahead-behind",
                "-z",
                "--untracked-files=normal",
            ],
            None,
        )?;
        let rows: Vec<&[u8]> = raw.split(|b| *b == 0).collect();
        let mut head = b"# branch.head ".to_vec();
        head.extend_from_slice(text(branch)?.as_bytes());
        require(
            rows.iter().take(2).any(|r| *r == head.as_slice()),
            "branch_changed",
            "",
        )?;
        let mut oid = b"# branch.oid ".to_vec();
        oid.extend_from_slice(text(item(pins, n)?)?.as_bytes());
        let clean = rows.last() == Some(&&b""[..])
            && rows.contains(&oid.as_slice())
            && rows[..rows.len() - 1].iter().all(|r| r.starts_with(b"# "));
        require(clean, "uncommitted_changes", n)?;
    }
    Ok(())
}

fn commit(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let w = c.need_value("workspace", item(a, "attempt")?)?;
    require(
        same(item(&w, "ticket")?, item(a, "ticket")?),
        "wrong_workspace",
        "",
    )?;
    let t = guard(c, item(&w, "ticket")?, item(&w, "id")?)?;
    validate(&w, None)?;
    // Check every component before staging any of them. Automatic staging
    // can erase an index-only path that the filesystem cannot represent.
    for path in dict(item(&w, "paths")?)?.values() {
        let names = git_bytes(
            text(path)?,
            &[
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            None,
        )?;
        delivery_inputs::path_text(&names)?;
    }
    let bases = item(&w, "bases")?.clone();
    let mut changed = Map::new();
    let mut pins = dict(&bases)?.clone();
    let mut trees = Map::new();
    let project = c.need_value("project", item(&t, "project")?)?;
    let assets = get_or(&project, "preserved_assets", json!({}))?;
    let scope = item(&t, "scope")?.clone();
    for (n, path) in dict(item(&w, "paths")?)? {
        let path = text(path)?;
        git(path, &["add", "-A", "--", "."])?;
        let base = text(item(&bases, n)?)?;
        let mut names: BTreeSet<String> = changed_paths(base, path)?.into_iter().collect();
        let both = git(path, &["rev-parse", "HEAD", "HEAD^{tree}"])?;
        let [current_head, tree] = two_lines(&both)?;
        trees.insert(n.clone(), json!(tree));
        if current_head != base {
            // Net tree differences alone lose a staged revert of an earlier checkpoint.
            // Keep its ancestry and check scope across all intermediate changes.
            let range = format!("{base}..HEAD");
            let history = git_bytes(
                path,
                &[
                    "log",
                    "--format=",
                    // Include changes made by merges themselves, even if a later merge undoes them.
                    "--diff-merges=first-parent",
                    "--name-only",
                    "--no-renames",
                    "-z",
                    &range,
                    "--",
                ],
                None,
            )?;
            for name in delivery_inputs::path_text(&history)?.split('\0') {
                if !name.is_empty() {
                    names.insert(name.to_string());
                }
            }
            names.extend(changed_paths("HEAD", path)?);
        }
        let preserved = get_or(&assets, n, json!({}))?;
        let preserved = py::iterate(&preserved)?;
        require(
            !preserved
                .iter()
                .any(|p| p.as_str().is_some_and(|s| names.contains(s))),
            "preserved_asset_changed",
            "",
        )?;
        for filename in &names {
            let full = format!("{n}/{filename}");
            require(super::scopes::matches(&full, &scope)?, "scope", &full)?;
            let item_path = Path::new(path).join(filename);
            require(
                !checks::PRIVATE.is_match(filename),
                "private_file",
                filename,
            )?;
            require(!is_symlink(&item_path), "private_file", filename)?;
            if is_dir(&item_path) {
                // A deleted file can now be a directory. New children have their own
                // scope and content checks. Do not admit a tracked directory entry.
                let literal = format!(":(literal){filename}");
                let staged = git_bytes(path, &["ls-files", "-z", "--", &literal], None)?;
                require(
                    !staged.split(|b| *b == 0).any(|s| s == filename.as_bytes()),
                    "private_file",
                    filename,
                )?;
            } else if exists(&item_path) {
                require(
                    is_file(&item_path) && !checks::SECRET.is_match(&read_bytes(&item_path)?),
                    "private_file",
                    filename,
                )?;
            }
        }
        if !names.is_empty() {
            changed.insert(n.clone(), json!(names.into_iter().collect::<Vec<_>>()));
        }
    }
    require(!changed.is_empty(), "no_change", "")?;
    let id = text(item(&t, "id")?)?.to_string();
    let title = item(&t, "title")?.clone();
    let mention =
        crate::pylib::re::Regex::new(&format!(r"(?<![\w.-]){}(?![\w.-])", re_escape(&id)));
    for n in changed.keys().cloned().collect::<Vec<_>>() {
        let path = text(item(item(&w, "paths")?, &n)?)?.to_string();
        let base = text(item(&bases, &n)?)?.to_string();
        let head = git(&path, &["rev-parse", "HEAD"])?;
        require(
            git(&path, &["merge-base", &head, &base])? == base,
            "base_changed",
            "",
        )?;
        let range = format!("{base}..HEAD");
        for subject in py::splitlines(&git(&path, &["log", "--format=%s", &range])?) {
            require(mention.search(subject).is_some(), "missing_ticket", "")?;
        }
        if head != base {
            // Publication sends ancestry too. A final deletion cannot sanitize a
            // secret that remains readable in an earlier local checkpoint.
            let history = git_bytes(&path, &["log", "--format=%B", &range], None)?;
            require(!checks::SECRET.is_match(&history), "private_history", &n)?;
            let ids = git(
                &path,
                &["rev-list", "--objects", "--no-object-names", &range],
            )?;
            let mut total: i64 = 0;
            for oid in py::splitlines(&ids) {
                if git(&path, &["cat-file", "-t", oid])? == "blob" {
                    total += py_int(&git(&path, &["cat-file", "-s", oid])?)?;
                    require(total <= 96 * 1024 * 1024, "source_budget", "")?;
                    let blob = git_bytes(&path, &["cat-file", "blob", oid], None)?;
                    require(!checks::SECRET.is_match(&blob), "private_history", &n)?;
                }
            }
        }
        let title_s = text(&title)?;
        require(
            !checks::SECRET.is_match(title_s.as_bytes()),
            "private_history",
            &n,
        )?;
        if !git(&path, &["diff", "--cached", "--name-only", "HEAD"])?.is_empty() {
            let trailer = super::github_app::work_item(c, &t, &n)?;
            let subject = format!(
                "{id} {}",
                py::slice(&py::split(title_s).join(" "), None, Some(120))
            );
            let mut args = vec!["commit", "-m", subject.as_str()];
            if !trailer.is_empty() {
                args.extend(["-m", trailer.as_str()]);
            }
            git(&path, &args)?;
        }
        let both = git(&path, &["rev-parse", "HEAD", "HEAD^{tree}"])?;
        let [pin, tree] = two_lines(&both)?;
        pins.insert(n.clone(), json!(pin));
        trees.insert(n.clone(), json!(tree));
    }
    let pins = Value::Object(pins);
    let cid = hashed(&json!([item(&w, "id")?, pins]))?[..32].to_string();
    let candidate = put(
        c,
        "candidate",
        &json!(cid),
        {
            let mut cand = json!({
                "project": item(&t, "project")?, "ticket": item(&t, "id")?, "attempt": item(&w, "id")?,
                "bases": bases,
            });
            if truthy(get(&w, "on")?) {
                cand["on"] = item(&w, "on")?.clone();
            }
            cand["pins"] = pins;
            cand["changed"] = Value::Object(changed);
            // A diagnostic for repeated trees. Never substitute it for a signed proof.
            cand["source_tree"] = json!(hashed(&Value::Object(trees))?);
            cand["created"] = json!(now());
            cand
        },
        &Value::Null,
    )?;
    let wid = record_id(item(&w, "id")?)?;
    super::economy::check_storage(c, &wid, item(&w, "paths")?)?;
    put(
        c,
        "workspace",
        item(&w, "id")?,
        with(&w, json!({"candidate": cid})),
        &Value::Null,
    )?;
    Ok(candidate)
}

/// `a, b = text.splitlines()`: ValueError unless there are exactly two lines.
fn two_lines(s: &str) -> Result<[String; 2], Error> {
    let lines = py::splitlines(s);
    match lines.as_slice() {
        [a, b] => Ok([a.to_string(), b.to_string()]),
        _ => Err(Error::raised("ValueError")),
    }
}

/// `int(text)` for Git's decimal output.
fn py_int(s: &str) -> Result<i64, Error> {
    let t = py::strip(s).replace('_', "");
    t.parse::<i64>().map_err(|_| Error::raised("ValueError"))
}

// ---- Plans.

/// `command_plan(policy)`: local and remote command sources without probing a worker or runtime.
pub fn command_plan(policy: &Value) -> Result<Value, Error> {
    let mut tests = list(&get_or(policy, "checks", json!([]))?)?;
    if truthy(get(policy, "product")?) {
        tests.push(json!({
            "id": "product", "argv": ["python3", "-m", "unittest", "-v"], "cwd": "app",
            "minimum": 2, "cases": ["test_slot", "test_order"],
        }));
    }
    let remote = get_or(policy, "remote_checks", json!([]))?;
    let environment = delivery_readiness_contract(policy)?;
    Ok(json!({"commands": tests, "remote": remote, "environment": environment}))
}

/// `Path.glob(pattern)` in one folder: names matching `pattern`, hidden files included.
fn glob(folder: &Path, pattern: &str) -> Result<Vec<PathBuf>, Error> {
    let Ok(entries) = std::fs::read_dir(folder) else {
        return Ok(Vec::new());
    };
    let mut out = Vec::new();
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        if py::fnmatch::fnmatchcase(&name, pattern)? {
            out.push(entry.path());
        }
    }
    Ok(out)
}

fn file_name(path: &Path) -> String {
    path.file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default()
}

/// `os.access(path, os.X_OK)`.
fn executable(path: &Path) -> bool {
    let Ok(c) = std::ffi::CString::new(path.as_os_str().as_encoded_bytes()) else {
        return false;
    };
    // SAFETY: access reads a NUL-terminated path and has no other preconditions.
    #[allow(unsafe_code)]
    unsafe {
        libc::access(c.as_ptr(), libc::X_OK) == 0
    }
}

/// `plan(p, t=None)`. `root` is the installed package (Python's `checks.ROOT.parent`).
pub fn plan(root: &Path, p: &Value, t: Option<&Value>) -> Result<Value, Error> {
    let policy = get_or(p, "policy", json!({}))?;
    let commands = command_plan(&policy)?;
    let (mut controls, mut conflicts): (Vec<Value>, Vec<Value>) = (Vec::new(), Vec::new());
    let known = get_or(&policy, "known_hooks", json!([]))?;
    for (repo, folder) in mirror_items(p)? {
        let mut hooks = glob(&Path::new(py::path_arg(text(&folder)?)?).join("hooks"), "*")?;
        hooks.sort();
        for hook in hooks {
            let name = file_name(&hook);
            if !name.ends_with(".sample") && executable(&hook) {
                controls.push(json!([
                    repo,
                    name,
                    sha256_hex(&read_bytes(&hook)?),
                    "disabled in controller"
                ]));
                if !py::within(&known, &json!(name))? {
                    conflicts.push(json!(format!("unregistered hook {name}")));
                }
            }
        }
        let inventory = get_or(p, "inventory", json!({}))?;
        let entry = get_or(&inventory, &repo, json!({}))?;
        for hook in list(&get_or(&entry, "hooks", json!([]))?)? {
            controls.push(json!([repo, hook, "source inventory", "not invoked"]));
            if !py::within(&known, &hook)? {
                conflicts.push(json!(format!("unregistered source hook {}", text(&hook)?)));
            }
        }
    }
    let mut ids: Vec<Value> = Vec::new();
    for s in list(item(&commands, "commands")?)?
        .iter()
        .chain(list(item(&commands, "remote")?)?.iter())
    {
        ids.push(item(s, "id")?.clone());
    }
    let review = code_review_policy(&policy)?;
    if truthy(&review) {
        ids.push(json!(REVIEW_OPERATION));
    }
    if rollout::enabled(&policy)? {
        ids.push(json!(rollout::CONTROL));
    }
    let mut unique: Vec<&Value> = Vec::new();
    for id in &ids {
        py::hashable(id)?;
        if !unique.iter().any(|u| same(u, id)) {
            unique.push(id);
        }
    }
    if unique.len() != ids.len() {
        conflicts.push(json!("duplicate check"));
    }
    if ids.iter().any(|x| is(x, READINESS_CONTROL)) {
        conflicts.push(json!("reserved environment control"));
    } else if truthy(item(item(&commands, "environment")?, "active")?) {
        ids.push(json!(READINESS_CONTROL));
    }
    for rule in list(&get_or(&policy, "required", json!([]))?)? {
        if !ids.iter().any(|x| same(x, &rule)) {
            conflicts.push(json!(format!("missing executor {}", text(&rule)?)));
        }
    }
    let assets = get_or(p, "preserved_assets", json!({}))?;
    let mut out = Map::new();
    if truthy(&assets) {
        out.insert(
            "preserved_assets".into(),
            super::quality_assets::summary(&assets)?,
        );
    }
    for (k, v) in dict(&commands)? {
        out.insert(k.clone(), v.clone());
    }
    out.insert("quality".into(), super::quality::plan(root, p, false)?);
    if truthy(&review) {
        out.insert("code_review".into(), review.clone());
    }
    out.insert("controls".into(), json!(controls));
    out.insert("conflicts".into(), json!(conflicts));
    out.insert("browser".into(), get_or(&policy, "product", json!(false))?);
    out.insert("image".into(), json!(checks::image(&policy)?));
    out.insert("authority".into(), json!("controller"));
    out.insert(
        "ticket".into(),
        match t {
            Some(t) if truthy(t) => item(t, "id")?.clone(),
            _ => Value::Null,
        },
    );
    out.insert("edit".into(), json!("static"));
    let has_assets = truthy(&assets);
    out.insert(
        "stages".into(),
        json!({
            "edit": "check.edit • current worktree",
            "staged": "check.edit stage=staged • Git index",
            "push": "check.edit stage=push • committed HEAD, local only",
            "candidate": "check.run • isolated pinned commands, attested services and product checks",
            "promotion": if has_assets { "Git review only • preserved assets" } else { "release.run • signed artifact readback" },
        }),
    );
    out.insert("push".into(), json!("local only"));
    out.insert(
        "scope".into(),
        json!(if has_assets {
            "pinned components excluding preserved assets"
        } else {
            "all pinned components"
        }),
    );
    let ticket = t.filter(|t| truthy(t));
    out.insert(
        "claims".into(),
        match ticket {
            Some(t) => item(t, "acceptance")?.clone(),
            None => json!([]),
        },
    );
    out.insert(
        "exclusions".into(),
        match ticket {
            Some(t) => get_or(t, "exclusions", json!([]))?,
            None => json!([]),
        },
    );
    let engine = root.join("engine");
    let mut files = Vec::new();
    for pattern in ["delivery*.*", "quality*.*", "execution*.*"] {
        files.extend(glob(&engine, pattern)?);
    }
    if truthy(&review) {
        for name in ["code_review.py", "review_protocol.py", "capabilities.py"] {
            files.push(engine.join(name));
        }
    }
    for name in [
        "core.py",
        "operations.py",
        "ops_writer.py",
        "knowledge.py",
        "economy_verify.py",
        "intent.py",
        "scopes.py",
        "ticket_refinement.py",
        "ticket_investigation.py",
        "assurance.py",
    ] {
        files.push(engine.join(name));
    }
    let mut inputs = Map::new();
    for f in files {
        inputs.insert(file_name(&f), json!(sha256_hex(&read_bytes(&f)?)));
    }
    out.insert("inputs".into(), Value::Object(inputs));
    Ok(Value::Object(out))
}

static UNSAFE_TEXT: LazyLock<crate::pylib::re::Regex> = LazyLock::new(|| {
    crate::pylib::re::Regex::icase(
        r"[<>@]|https?://|\b[A-Z]{2,}-\d+|\b(private|secret|confidential|password|token|CVE|guarantee|faster|speedup|instant|100%)\b|\d+%",
    )
});
static UNSAFE_TIME: LazyLock<crate::pylib::re::Regex> = LazyLock::new(|| {
    crate::pylib::re::Regex::icase(concat!(
        r"\b(?:twice|times as|as fast|quicker|speedier|within|in|under|less than|up to)\s+",
        r"(?:as fast|(?:an?|one|two|three|\d+(?:\.\d+)?)\s*(?:milliseconds?|ms|seconds?|minutes?|hours?|days?|x))\b",
        r"|\b\d+(?:\.\d+)?\s*(?:ms|seconds?|minutes?|hours?|days?|x)\b",
    ))
});
/// Python's pattern spells `más rápid[oa]s?|instantáne[oa]s?`; under IGNORECASE its `á` also
/// matches `Á` (and nothing else), so the translation spells both.
static UNSAFE_SPEED: LazyLock<crate::pylib::re::Regex> = LazyLock::new(|| {
    crate::pylib::re::Regex::icase(concat!(
        r"\b(?:faster|quicker|speedup|speedier|accelerat\w+|instantly|",
        r"half the time|no waiting|without delay|in seconds|milliseconds|",
        r"m[áÁ]s r[áÁ]pid[oa]s?|instant[áÁ]ne[oa]s?|sin demora|en segundos)\b",
    ))
});

const NOTE_FIELDS: [&str; 6] = [
    "title",
    "body",
    "action",
    "restriction",
    "migration",
    "deadline",
];

/// `validate_note(note)`: customer copy without links, identifiers, secrets or speed claims.
pub fn validate_note(note: &Value) -> Result<Value, Error> {
    let es_ok = note
        .as_object()
        .is_some_and(|m| m.get("es").is_none_or(Value::is_object));
    require(es_ok, "unsafe_note", "")?;
    let second = get_or(note, "es", note.clone())?;
    for data in [note, &second] {
        let mut fields = vec!["title", "body"];
        for key in ["action", "restriction", "migration", "deadline"] {
            if has(data, key)? {
                fields.push(key);
            }
        }
        for k in fields {
            let v = get_or(data, k, json!(""))?;
            let ok = match &v {
                Value::String(v) => {
                    let stripped = py::strip(v);
                    let n = py::len(stripped);
                    0 < n
                        && n <= 700
                        && v == stripped
                        && UNSAFE_TEXT.search(v).is_none()
                        && UNSAFE_TIME.search(v).is_none()
                        && UNSAFE_SPEED.search(v).is_none()
                        && !checks::SECRET.is_match(v.as_bytes())
                }
                _ => false,
            };
            require(ok, "unsafe_note", k)?;
        }
    }
    let mut out = Map::new();
    for k in NOTE_FIELDS {
        if let Some(v) = dict(note)?.get(k) {
            out.insert(k.into(), v.clone());
        }
    }
    if let Some(es) = dict(note)?.get("es") {
        let es = dict(es)?;
        require(
            out.keys().all(|k| es.contains_key(k)),
            "incomplete_translation",
            "",
        )?;
        let mut translated = Map::new();
        for k in out.keys() {
            translated.insert(k.clone(), es[k].clone());
        }
        out.insert("es".into(), Value::Object(translated));
    }
    Ok(Value::Object(out))
}

/// `serving_policy(policy)`: editing copy approvals does not change a signed deployment.
pub fn serving_policy(policy: &Value) -> Result<Value, Error> {
    let mut kept = Map::new();
    for (k, v) in dict(policy)? {
        if k != "note_contracts" && k != "require_note_contracts" {
            kept.insert(k.clone(), v.clone());
        }
    }
    Ok(json!(hashed(&Value::Object(kept))?))
}

/// `note_contract(policy, change)`: the owner-approved copy for a change, if any.
pub fn note_contract(policy: &Value, change: &Value) -> Result<Option<Value>, Error> {
    let contracts = get_or(policy, "note_contracts", json!({}))?;
    require_v(contracts.is_object(), "unapproved_claim", change)?;
    py::hashable(change)?;
    let Some(contract) = change
        .as_str()
        .and_then(|k| dict(&contracts).ok()?.get(k))
        .cloned()
    else {
        return Ok(None);
    };
    let checks_ok = match get(&contract, "checks") {
        Ok(Value::Array(rules)) => {
            !rules.is_empty()
                && rules
                    .iter()
                    .all(|r| r.as_str().is_some_and(|s| !py::strip(s).is_empty()))
        }
        _ => false,
    };
    let ok = contract.is_object()
        && checks_ok
        && get_or(&contract, "corrections", json!([]))?.is_array();
    require_v(ok, "unapproved_claim", change)?;
    let audience = safe(&get_or(&contract, "audience", json!("public"))?)?;
    let mut copies = vec![get(&contract, "note")?.clone()];
    copies.extend(list(&get_or(&contract, "corrections", json!([]))?)?);
    for copy in copies {
        let ok = copy.is_object() && is(&get_or(&copy, "audience", json!(audience))?, &audience);
        require_v(ok, "unapproved_claim", change)?;
    }
    Ok(Some(contract))
}

/// `changes(t, policy)`: the release-note entry for one ticket.
pub fn changes(t: &Value, policy: &Value) -> Result<Value, Error> {
    let mut key = get(t, "prd")?.clone();
    if !truthy(&key) {
        key = get(t, "parent")?.clone();
    }
    if !truthy(&key) {
        key = item(t, "id")?.clone();
    }
    let contract = note_contract(policy, &key)?;
    let mut note = get(t, "note")?.clone();
    let mut audience = json!("public");
    let mut journey = Value::Null;
    let public;
    if !note.is_null() || contract.is_some() {
        // A ticket may suggest text or add evidence, never authorize its own claims.
        if note.is_null() {
            note = get(contract.as_ref().expect("contract"), "note")?.clone();
        }
        public = validate_note(&note)?;
        let approved = match &contract {
            Some(contract) => same(&public, &validate_note(get(contract, "note")?)?),
            None => false,
        };
        require_v(approved, "unapproved_claim", &key)?;
        let contract = contract.as_ref().expect("contract");
        audience = json!(safe(&get_or(contract, "audience", json!("public"))?)?);
        require_v(
            same(&get_or(&note, "audience", audience.clone())?, &audience),
            "unapproved_claim",
            &key,
        )?;
    } else if is(get(t, "scenario")?, "waitlist") {
        journey = json!("waitlist");
        public = json!({
            "title": "Join the waitlist for an earlier visit",
            "body": "Choose Join waitlist in Appointments. Keep your visit until you accept another time. Declining an offer keeps your booking.",
            "es": {
                "title": "Lista de espera",
                "body": "Elige la lista de espera en Citas. Tu reserva se mantiene hasta que aceptes otro horario.",
            },
        });
    } else if is(get(t, "scenario")?, "checkout") {
        journey = json!("checkout");
        public = json!({"title": "Checkout update", "body": "This version includes changes to order processing."});
    } else {
        public = json!({
            "title": "Maintenance",
            "body": "No customer-facing changes announced in this version.",
            "es": {"title": "Mantenimiento", "body": "No se anuncian novedades en esta versión."},
        });
    }
    let metadata = if truthy(&note) {
        note.clone()
    } else {
        json!({})
    };
    let evidence = get_or(&metadata, "evidence", json!([]))?;
    let evidence_ok = match &evidence {
        Value::Array(items) => items.iter().all(Value::is_string),
        _ => false,
    };
    require(evidence_ok, "note_evidence", "")?;
    let default_category = if truthy(&note) || truthy(&journey) {
        "change"
    } else {
        "maintenance"
    };
    let category = safe(&get_or(&metadata, "category", json!(default_category))?)?;
    let surface = safe(&get_or(&metadata, "surface", json!("product"))?)?;
    let mut all: BTreeSet<String> = evidence
        .as_array()
        .expect("list")
        .iter()
        .map(|v| v.as_str().expect("str").to_string())
        .collect();
    if let Some(contract) = &contract {
        for rule in list(item(contract, "checks")?)? {
            all.insert(text(&rule)?.to_string());
        }
    }
    Ok(json!({
        "id": key, "category": category, "surface": surface,
        "checks": all.into_iter().collect::<Vec<_>>(), "journey": journey, "audience": audience,
        "note": public, "tickets": [item(t, "id")?], "before": get(t, "before")?,
        "after": item(t, "acceptance")?,
    }))
}

/// `feed(c, project, audience="public", release=None)`: current and past customer notes.
pub fn feed(
    c: &Store,
    project: &Value,
    audience: &Value,
    release: &Value,
) -> Result<Vec<Value>, Error> {
    let state = get_record(c, "deployment", project)?;
    let mut rid = if truthy(release) {
        release.clone()
    } else {
        get(&state, "active")?.clone()
    };
    let mut result = Vec::new();
    let mut seen: Vec<Value> = Vec::new();
    while truthy(&rid) {
        py::hashable(&rid)?;
        require(!seen.iter().any(|s| same(s, &rid)), "release_cycle", "")?;
        seen.push(rid.clone());
        let r = c.need_value("release", &rid)?;
        require(
            same(item(&r, "project")?, project)
                && one_of(
                    item(&r, "state")?,
                    &["active", "retired", "withdrawn", "canary", "paused"],
                ),
            "not_serving",
            "",
        )?;
        let m = item(&r, "manifest")?.clone();
        let correction = c.get_value("correction", &rid)?;
        let notes = if is(item(&r, "state")?, "withdrawn") {
            vec![json!({"title": "Withdrawn", "body": "An earlier version has been restored."})]
        } else {
            let edits = match &correction {
                Some(v) if truthy(v) => get_or(v, "entries", json!({}))?,
                _ => json!({}),
            };
            let mut notes = Vec::new();
            for change in list(item(&m, "changes")?)? {
                let shown = item(&change, "audience")?;
                if is(shown, "public") || same(shown, audience) {
                    let key = hashed(&change)?;
                    notes.push(get_or(&edits, &key, item(&change, "note")?.clone())?);
                }
            }
            notes
        };
        result.push(history_entry(&m, notes)?);
        rid = get(&m, "previous")?.clone();
    }
    Ok(result)
}

fn history_entry(manifest: &Value, notes: Vec<Value>) -> Result<Value, Error> {
    let mut entry = json!({
        "version": item(manifest, "version")?, "date": item(manifest, "date")?, "notes": notes,
    });
    let client = get(manifest, "client_version")?;
    if truthy(client) {
        entry["client_version"] = client.clone();
    }
    Ok(entry)
}

/// One work item's contribution to a reconciliation: the candidate and its `repo/path` set.
type Contribution = (Value, BTreeSet<String>);

/// Blob identities by file name at one pin (`None` where the file is absent).
type Identities = HashMap<String, Option<Vec<u8>>>;

/// `surviving_paths(project, prior, material, contributions)`: cancel complete file reversions,
/// even when a later change touches the file again.
fn surviving_paths(
    project: &Value,
    prior: &Value,
    material: &BTreeSet<String>,
    contributions: &[Contribution],
) -> Result<HashMap<String, BTreeSet<String>>, Error> {
    let mut touches: Vec<(String, Vec<Value>)> = Vec::new();
    let mut result: HashMap<String, BTreeSet<String>> = HashMap::new();
    for (work, paths) in contributions {
        let id = record_id(item(work, "id")?)?;
        let shared: BTreeSet<String> = material.intersection(paths).cloned().collect();
        for path in &shared {
            match touches.iter_mut().find(|(p, _)| p == path) {
                Some((_, works)) => works.push(work.clone()),
                None => touches.push((path.clone(), vec![work.clone()])),
            }
        }
        result.insert(id, shared);
    }
    // Only overlapping edits need history. Share reads within this reconciliation
    // by immutable tree and repository, never across independent preflights.
    let mut groups: Vec<((String, String), Value, BTreeSet<String>)> = Vec::new();
    let mut histories: Vec<(String, Vec<Value>)> = Vec::new();
    for (path, works) in &touches {
        if works.len() < 2 {
            continue;
        }
        let (repo, name) = path
            .split_once('/')
            .ok_or_else(|| Error::raised("ValueError"))?;
        let mut pins = vec![item(prior, repo)?.clone()];
        for work in works {
            pins.push(item(item(work, "pins")?, repo)?.clone());
        }
        for pin in &pins {
            let key = (repo.to_string(), canon(pin)?);
            match groups.iter_mut().find(|(k, _, _)| *k == key) {
                Some((_, _, names)) => {
                    names.insert(name.to_string());
                }
                None => groups.push((key, pin.clone(), BTreeSet::from([name.to_string()]))),
            }
        }
        histories.push((path.clone(), pins));
    }
    let mut entries: HashMap<(String, String), Identities> = HashMap::new();
    for ((repo, key), pin, names) in &groups {
        let names: Vec<String> = names.iter().cloned().collect();
        let found =
            delivery_inputs::identities(item(mirrors(project)?, repo)?, pin, &names, &mut git_fn)?;
        entries.insert((repo.clone(), key.clone()), found.into_iter().collect());
    }
    let identity = |repo: &str, pin: &Value, name: &str| -> Result<Option<Vec<u8>>, Error> {
        entries
            .get(&(repo.to_string(), canon(pin)?))
            .and_then(|m| m.get(name))
            .cloned()
            .ok_or_else(|| Error::raised("KeyError"))
    };
    for (path, pins) in &histories {
        let (repo, name) = path.split_once('/').expect("split");
        let works = &touches.iter().find(|(p, _)| p == path).expect("touch").1;
        let mut stack: Vec<(Option<Vec<u8>>, Option<String>)> =
            vec![(identity(repo, &pins[0], name)?, None)];
        for (work, pin) in works.iter().zip(pins[1..].iter()) {
            let current = identity(repo, pin, name)?;
            let id = record_id(item(work, "id")?)?;
            match stack.iter().position(|(entry, _)| *entry == current) {
                None => stack.push((current, Some(id))),
                Some(found) => {
                    for (_, key) in &stack[found + 1..] {
                        if let Some(set) = key.as_ref().and_then(|k| result.get_mut(k)) {
                            set.remove(path);
                        }
                    }
                    if let Some(set) = result.get_mut(&id) {
                        set.remove(path);
                    }
                    stack.truncate(found + 1);
                }
            }
        }
    }
    Ok(result)
}

/// `reconcile(c, p, candidate, previous, review=False)`: account for commits since the serving
/// release, including intervening landings.
/// `since(c, p, previous)`: where the serving release stands in each repository, and which
/// repositories it did not have yet.
///
/// One that joined the project later counts from the state it came with.
pub fn since(c: &Store, p: &Value, previous: &Value) -> Result<(Value, Vec<String>), Error> {
    if !truthy(previous) {
        let mut initial = Map::new();
        for (n, i) in dict(item(p, "inventory")?)? {
            initial.insert(n.clone(), item(i, "head")?.clone());
        }
        return Ok((Value::Object(initial), Vec::new()));
    }
    let prior = item(
        item(&c.need_value("release", previous)?, "manifest")?,
        "pins",
    )?
    .clone();
    let spoken = delivery_inputs::spoken(p, &prior)?;
    let mut first: Vec<String> = dict(item(p, "mirrors")?)?
        .keys()
        .filter(|k| !spoken.contains_key(*k))
        .cloned()
        .collect();
    first.sort();
    let mut out = dict(&prior)?.clone();
    for n in &first {
        let head = item(item(item(p, "joined")?, n)?, "head")?.clone();
        out.insert(n.clone(), head);
    }
    Ok((Value::Object(out), first))
}

pub fn reconcile(
    c: &mut Store,
    p: &Value,
    candidate: &Value,
    previous: &Value,
    review: bool,
) -> Result<(Vec<Value>, Value), Error> {
    let (prior, first) = since(c, p, previous)?;
    let mut material: BTreeSet<String> = BTreeSet::new();
    let mut unlinked: Vec<(String, BTreeSet<String>)> = Vec::new();
    for (n, path) in mirror_items(p)? {
        let path = text(&path)?;
        let base = item(&prior, &n)?;
        let tip = item(item(candidate, "pins")?, &n)?;
        let (base_s, tip_s) = (text(base)?, text(tip)?);
        require(
            git(path, &["merge-base", base_s, tip_s])? == base_s,
            "nonlinear_release",
            &n,
        )?;
        // Equal pins have no intervening commits. Still read both trees below:
        // a present commit can refer to a missing tree.
        let commits = if same(base, tip) {
            BTreeSet::new()
        } else {
            let range = format!("{base_s}..{tip_s}");
            py::splitlines(&git(path, &["rev-list", &range])?)
                .into_iter()
                .map(str::to_string)
                .collect()
        };
        unlinked.push((n.clone(), commits));
        let paths = git_bytes(
            path,
            &[
                "diff",
                "--no-renames",
                "--name-only",
                "-z",
                base_s,
                tip_s,
                "--",
            ],
            None,
        )?;
        for s in delivery_inputs::path_text(&paths)?.split('\0') {
            if !s.is_empty() {
                material.insert(format!("{n}/{s}"));
            }
        }
    }
    let pid = item(p, "id")?;
    let cid = item(candidate, "id")?;
    let mut works = Vec::new();
    for r in c.all("pr")? {
        if is(item(&r, "state")?, "landed")
            && same(item(&r, "project")?, pid)
            && !same(item(&r, "id")?, cid)
        {
            works.push(r);
        }
    }
    let mut works: Vec<Value> = works
        .iter()
        .map(|x| c.need_value("candidate", item(x, "id")?))
        .collect::<Result<_, _>>()?;
    works.push(candidate.clone());
    let mut contributions: Vec<Contribution> = Vec::new();
    for work in works {
        let mut applicable = false;
        let changed = item(&work, "changed")?.clone();
        for n in keys(&changed)? {
            let tip = item(item(&work, "pins")?, &n)?;
            let set = &mut unlinked
                .iter_mut()
                .find(|(k, _)| *k == n)
                .ok_or_else(|| Error::raised("KeyError"))?
                .1;
            py::hashable(tip)?;
            if !tip.as_str().is_some_and(|t| set.contains(t)) {
                continue;
            }
            applicable = true;
            let range = format!(
                "{}..{}",
                text(item(item(&work, "bases")?, &n)?)?,
                text(tip)?
            );
            let included = git(text(item(mirrors(p)?, &n)?)?, &["rev-list", &range])?;
            for oid in py::splitlines(&included) {
                set.remove(oid);
            }
        }
        if !applicable {
            continue;
        }
        let mut paths = BTreeSet::new();
        for (n, names) in dict(&changed)? {
            for s in list(names)? {
                paths.insert(format!("{n}/{}", text(&s)?));
            }
        }
        contributions.push((work, paths));
    }
    let surviving = surviving_paths(p, &prior, &material, &contributions)?;
    let mut records = Map::new();
    let mut cancelled: Vec<Value> = Vec::new();
    type Identity = (Value, Value, String);
    let mut grouped: Vec<(Identity, Value)> = Vec::new();
    let policy = item(p, "policy")?.clone();
    for (work, _) in &contributions {
        let wid = record_id(item(work, "id")?)?;
        let kept = surviving.get(&wid).cloned().unwrap_or_default();
        if kept.is_empty() {
            cancelled.push(item(work, "ticket")?.clone());
            continue;
        }
        let task = c.need_value("ticket", item(work, "ticket")?)?;
        let intent = item(&c.need_value("attempt", item(work, "attempt")?)?, "intent")?.clone();
        let state = item(&task, "state")?;
        let ok = same(&intent, &super::knowledge::pins(c, &task, None)?)
            && !truthy(item(&task, "hold")?)
            && (!one_of(state, &["cancelled", "rejected", "suspended"])
                || (same(item(work, "id")?, cid)
                    && is(state, "suspended")
                    && is(get(&task, "cause")?, "deployment_uncertain")));
        require_v(ok, "stale_companion", item(&task, "id")?)?;
        if !same(item(work, "id")?, cid) {
            let proof = c.need_value("proof", item(work, "id")?)?;
            let fresh = same(item(&task, "project")?, pid) && !work_blockers(c, &task, false)?;
            require_v(fresh, "stale_companion", item(&task, "id")?)?;
            let fingerprint = ticket_refinement_fingerprint(&task)?;
            // A deferred pre-upgrade landing must earn fresh proof on the combined files below.
            let ok = truthy(item(&proof, "passed")?)
                && same(
                    item(&c.need_value("pr", item(work, "id")?)?, "verified_run")?,
                    item(&proof, "run")?,
                )
                && same(
                    &get_or(item(&proof, "manifest")?, "acceptance", fingerprint.clone())?,
                    &fingerprint,
                );
            require(ok, "companion_proof", "")?;
            for reference in list(item(&proof, "evidence")?)? {
                read_ref(c, &reference)?;
            }
            records.insert(
                wid.clone(),
                json!({
                    "run": item(&proof, "run")?, "evidence": item(&proof, "evidence")?,
                    "intent": intent, "ticket": item(&task, "id")?, "acceptance": fingerprint,
                }),
            );
        }
        let mut entry = changes(&task, &policy)?;
        entry["paths"] = json!(kept.into_iter().collect::<Vec<_>>());
        let identity = (
            item(&entry, "id")?.clone(),
            item(&entry, "audience")?.clone(),
            hashed(item(&entry, "note")?)?,
        );
        match grouped
            .iter_mut()
            .find(|(k, _)| same(&k.0, &identity.0) && same(&k.1, &identity.1) && k.2 == identity.2)
        {
            None => grouped.push((identity, entry)),
            Some((_, group)) => {
                require(
                    same(item(group, "surface")?, item(&entry, "surface")?)
                        && same(item(group, "category")?, item(&entry, "category")?),
                    "conflicting_change",
                    "",
                )?;
                for field in ["checks", "paths"] {
                    let mut union: BTreeSet<String> = BTreeSet::new();
                    for v in list(item(group, field)?)?
                        .into_iter()
                        .chain(list(item(&entry, field)?)?)
                    {
                        union.insert(text(&v)?.to_string());
                    }
                    group[field] = json!(union.into_iter().collect::<Vec<_>>());
                }
                let mut tickets = list(item(group, "tickets")?)?;
                tickets.push(item(&task, "id")?.clone());
                group["tickets"] = json!(tickets);
                let mut after = list(item(group, "after")?)?;
                after.extend(list(item(&task, "acceptance")?)?);
                group["after"] = json!(after);
            }
        }
    }
    let entries: Vec<Value> = grouped.into_iter().map(|(_, v)| v).collect();
    let mut result = json!({
        "material": material.into_iter().collect::<Vec<_>>(), "cancelled": cancelled,
        "companions": records,
    });
    if !first.is_empty() {
        // The serving release has nothing of these. What they came with goes out for the first
        // time too.
        let mut went = Map::new();
        for n in &first {
            went.insert(n.clone(), item(&prior, n)?.clone());
        }
        result["first_release"] = Value::Object(went);
    }
    if !truthy(item(candidate, "changed")?) && truthy(get(candidate, "ticket")?) {
        let ticket = get_record(c, "ticket", item(candidate, "ticket")?)?;
        let request = get_or(&ticket, "release_request", json!({}))?;
        if py::within(&request, &json!("history"))? {
            let receipt = delivery_baseline_approved_archive(c, p, item(&request, "history")?)?;
            let commits = item(&receipt, "commits")?;
            let mut matches = same(item(&receipt, "previous")?, previous)
                && same(item(&request, "revision")?, item(p, "rev")?)
                && same(item(candidate, "bases")?, item(candidate, "pins")?)
                && same(item(candidate, "pins")?, item(&receipt, "pins")?)
                && same(item(&receipt, "pins")?, item(&request, "pins")?);
            if matches {
                for (name, values) in &unlinked {
                    let listed: BTreeSet<String> = list(item(commits, name)?)?
                        .iter()
                        .map(|v| text(v).map(str::to_string))
                        .collect::<Result<_, _>>()?;
                    if *values != listed {
                        matches = false;
                        break;
                    }
                }
            }
            require(matches, "history_changed", "")?;
            result["archive"] = receipt;
            return Ok((entries, result));
        }
    }
    if unlinked.iter().any(|(_, v)| !v.is_empty()) {
        // A verified PR can start on someone else's upstream work. It cannot
        // attest those commits for delivery. An external merge needs its own base evidence.
        let mut shown = Map::new();
        for (k, v) in &unlinked {
            if !v.is_empty() {
                shown.insert(k.clone(), json!(v.iter().take(2).collect::<Vec<_>>()));
            }
        }
        require(
            review && truthy(item(candidate, "changed")?),
            "untracked_commit",
            &py::str(&Value::Object(shown)),
        )?;
        let mut upstream = Map::new();
        for (repo, unknown) in &unlinked {
            if unknown.is_empty() {
                continue;
            }
            let base = item(item(candidate, "bases")?, repo)?.clone();
            let seen = publication_observed_base(c, p, repo, &base)?;
            let range = format!("{}..{}", text(item(&prior, repo)?)?, text(&base)?);
            let ancestors = git(text(item(mirrors(p)?, repo)?)?, &["rev-list", &range])?;
            let ancestors: HashSet<&str> = py::splitlines(&ancestors).into_iter().collect();
            require(
                unknown.iter().all(|u| ancestors.contains(u.as_str())),
                "untracked_commit",
                "",
            )?;
            let sorted: Vec<&String> = unknown.iter().collect();
            upstream.insert(
                repo.clone(),
                with(
                    &seen,
                    json!({"commits": unknown.len(), "digest": hashed(&json!(sorted))?}),
                ),
            );
        }
        result["upstream"] = Value::Object(upstream);
    }
    Ok((entries, result))
}

/// `bind_commands(c, p, t, candidate, spec)`.
pub fn bind_commands(
    c: &mut Store,
    p: &Value,
    t: &Value,
    candidate: &Value,
    spec: &mut Value,
) -> Result<(), Error> {
    super::knowledge::bind_checks(c, t, spec, item(p, "policy")?)?;
    delivery_readiness_attach_commands(spec, item(p, "policy")?)?;
    if truthy(item(spec, "outside_scope")?) {
        delivery_scope_check_documents(spec, t, candidate)?;
    }
    Ok(())
}

/// `resolved_plan(c, p, t, candidate=None)`.
pub fn resolved_plan(
    c: &mut Store,
    p: &Value,
    t: &Value,
    candidate: Option<&Value>,
) -> Result<Value, Error> {
    let candidate = match candidate {
        Some(v) => v.clone(),
        None => {
            let attempt = get(t, "attempt")?;
            let attempt = if truthy(attempt) {
                attempt.clone()
            } else {
                json!("")
            };
            let workspace = get_record(c, "workspace", &attempt)?;
            let mut cid = get(&workspace, "candidate")?.clone();
            if !truthy(&cid) {
                cid = get(t, "candidate")?.clone();
            }
            if truthy(&cid) {
                c.need_value("candidate", &cid)?
            } else {
                json!({"pins": heads(p)?})
            }
        }
    };
    let id = item(t, "id")?;
    require(
        same(&get_or(&candidate, "ticket", id.clone())?, id),
        "wrong_candidate",
        "",
    )?;
    let root = c.root.clone();
    let mut spec = plan(&root, p, Some(t))?;
    let drivers = checks::driver_digest(&root)?;
    let pins = item(&candidate, "pins")?.clone();
    let python = super::quality::sys_version()?;
    let policy = item(p, "policy")?;
    let target = get_or(
        &get_or(policy, "remote_target", json!({}))?,
        "origin",
        json!("local"),
    )?;
    for (k, v) in [
        ("drivers", json!(drivers)),
        ("pins", pins),
        ("version_clients", json!([])),
        ("python", json!(python)),
        ("staged", json!("scope and private file checks")),
        ("release", json!("signed readback")),
        ("target", target),
    ] {
        spec[k] = v;
    }
    if truthy(get(&spec, "preserved_assets")?) || truthy(get(t, "review_target")?) {
        spec["release"] = json!("disabled");
        spec["target"] = json!("Git review only");
        spec["review_only"] = json!(true);
    }
    spec["acceptance"] = ticket_refinement_plan(c, p, t)?;
    let rows = list(item(item(&spec, "acceptance")?, "criteria")?)?;
    let linked: Vec<&Value> = rows
        .iter()
        .filter(|r| r.as_object().is_some_and(|m| m.contains_key("link")))
        .collect();
    let mixed = !linked.is_empty() && rows.iter().any(|r| has(r, "path").unwrap_or(false));
    let must_change = linked
        .iter()
        .any(|r| truthy(get(r, "must_change").unwrap_or(&Value::Null)));
    if !truthy(get(t, "release_request")?) && (mixed || must_change) {
        let pins = get_or(&candidate, "bases", item(&candidate, "pins")?.clone())?;
        spec["change_baseline"] = super::delivery_cases::latest_base(c, p, &pins)?;
    }
    bind_commands(c, p, t, &candidate, &mut spec)?;
    if truthy(item(&spec, "browser")?) {
        spec["runtime"] = checks::browser_identity(&root)?;
    }
    super::assurance::apply(c, p, t, &candidate, &mut spec)?;
    let spec = super::execution::attach(c, spec, p, Some(t))?;
    inventory_controls(p, spec)
}

/// `inventory_controls(p, spec)`: pinned automation and client entries in the checked sources.
pub fn inventory_controls(p: &Value, mut spec: Value) -> Result<Value, Error> {
    // A nested HTML input may drive a tool rather than a shipped UI. Keep it
    // in the checked sources. Bind the owner's classification to its siblings too.
    let policy = item(p, "policy")?.clone();
    let mut reviews = dict(&get_or(&policy, "non_client_entries", json!({}))?)?.clone();
    let client_entries = get_or(&policy, "client_entries", json!([]))?;
    let known_controls = get_or(&policy, "known_controls", json!([]))?;
    let strict = truthy(get(&policy, "strict_controls")?);
    const NAMED: [&str; 11] = [
        ".pre-commit-config.yaml",
        "lefthook.yml",
        "Jenkinsfile",
        ".gitlab-ci.yml",
        ".agents/hooks.json",
        ".claude/settings.json",
        ".codex/config.toml",
        ".codex/hooks.json",
        ".cursor/hooks.json",
        ".pre-commit-config.yml",
        "lefthook.yaml",
    ];
    const FOLDERS: [&str; 7] = [
        ".github/workflows/",
        ".husky/",
        ".githooks/",
        ".claude/hooks/",
        ".circleci/",
        ".codex/hooks/",
        ".buildkite/",
    ];
    let pins = dict(item(&spec, "pins")?)?.clone();
    for (repo, pin) in &pins {
        let mirror = text(item(mirrors(p)?, repo)?)?.to_string();
        let pin_s = text(pin)?;
        let files = delivery_inputs::paths(&json!(mirror), &json!(pin_s), &mut git_fn)?;
        for name in files.iter().map(String::as_str) {
            let copilot_hook = name.starts_with(".github/hooks/")
                && name.ends_with(".json")
                && name.matches('/').count() == 2;
            if copilot_hook || FOLDERS.iter().any(|f| name.starts_with(f)) || NAMED.contains(&name)
            {
                push(
                    &mut spec,
                    "controls",
                    json!([repo, name, "pinned", "not invoked"]),
                )?;
                if strict && !py::within(&known_controls, &json!(name))? {
                    push(
                        &mut spec,
                        "conflicts",
                        json!(format!("unregistered control {name}")),
                    )?;
                }
            }
            let key = format!("{repo}/{name}");
            let explicit = py::within(&client_entries, &json!(key))?;
            let review = reviews.shift_remove(&key).unwrap_or(Value::Null);
            if truthy(&review) {
                let folder = name.rsplit_once('/').map_or(name, |(f, _)| f);
                let object = format!("{pin_s}:{folder}");
                if same(
                    &json!(git(&mirror, &["rev-parse", &object])?),
                    item(&review, "tree")?,
                ) {
                    push(
                        &mut spec,
                        "controls",
                        json!([repo, name, item(&review, "tree")?, item(&review, "reason")?]),
                    )?;
                    if !explicit {
                        continue;
                    }
                } else {
                    push(
                        &mut spec,
                        "conflicts",
                        json!(format!("changed non-client entry {key}")),
                    )?;
                }
            }
            let base = crate::pylib::text::lower(name);
            let base = base.rsplit('/').next().unwrap_or_default();
            let client = (base == "index.html"
                && !name.starts_with("examples/")
                && !name.starts_with("tests/"))
                || [
                    ".swift",
                    "Activity.kt",
                    "Activity.java",
                    ".xaml",
                    ".storyboard",
                ]
                .iter()
                .any(|s| name.ends_with(s))
                || explicit;
            if client {
                push(&mut spec, "version_clients", json!(key))?;
            }
        }
    }
    let mut missing: Vec<&String> = reviews.keys().collect();
    missing.sort();
    for key in missing {
        push(
            &mut spec,
            "conflicts",
            json!(format!("missing non-client entry {key}")),
        )?;
    }
    let clients = list(item(&spec, "version_clients")?)?;
    if !clients.is_empty() && !truthy(item(&spec, "browser")?) {
        // Non-Orchard clients must supply an independent installed-client verdict.
        let components: BTreeSet<String> = clients
            .iter()
            .map(|p| text(p).map(|s| s.split('/').next().unwrap_or_default().to_string()))
            .collect::<Result<_, _>>()?;
        let remote = list(item(&spec, "remote")?)?;
        for component in components {
            let required = [
                format!("version:{component}"),
                format!("history:{component}"),
            ];
            let mut found = false;
            for x in &remote {
                let cases = list(item(x, "cases")?)?;
                if required.iter().all(|r| cases.iter().any(|c| is(c, r))) {
                    found = true;
                    break;
                }
            }
            if !found {
                push(
                    &mut spec,
                    "conflicts",
                    json!(format!(
                        "missing rendered version/history verifier for {component}"
                    )),
                )?;
            }
        }
    }
    Ok(spec)
}

/// `spec[field].append(value)`.
fn push(spec: &mut Value, field: &str, value: Value) -> Result<(), Error> {
    match spec.get_mut(field) {
        Some(Value::Array(items)) => {
            items.push(value);
            Ok(())
        }
        Some(_) => Err(Error::raised("AttributeError")),
        None => Err(Error::raised("KeyError")),
    }
}

/// `inspection_plan(c, t, cid=None)`.
pub fn inspection_plan(c: &mut Store, t: &Value, cid: &Value) -> Result<Value, Error> {
    let p = c.need_value("project", item(t, "project")?)?;
    let attempt = get(t, "attempt")?;
    let attempt = if truthy(attempt) {
        attempt.clone()
    } else {
        json!("")
    };
    let workspace = get_record(c, "workspace", &attempt)?;
    let mut cid = cid.clone();
    if !truthy(&cid) {
        cid = get(&workspace, "candidate")?.clone();
    }
    if !truthy(&cid) {
        cid = get(t, "candidate")?.clone();
    }
    if truthy(&cid) {
        let candidate = c.need_value("candidate", &cid)?;
        return Ok(recipe(c, &candidate, &p, t, true)?.0);
    }
    let mut plan = resolved_plan(c, &p, t, None)?;
    let active = get(&get_record(c, "deployment", item(&p, "id")?)?, "active")?.clone();
    plan["prd_checks"] = super::delivery_review::resolve(
        c,
        &p,
        t,
        &Value::Null,
        &json!({"companions": {}}),
        &active,
    )?;
    Ok(plan)
}

/// `datetime.date.fromtimestamp(t).isoformat()`, in the local time zone.
fn local_date(t: &Value) -> Result<String, Error> {
    let seconds = match t {
        Value::Bool(b) => i64::from(*b),
        Value::Number(n) => match n.as_i64() {
            Some(i) => i,
            None => {
                let f = n.as_f64().ok_or_else(|| Error::raised("OverflowError"))?;
                if !f.is_finite() {
                    return Err(Error::raised("ValueError"));
                }
                f.floor() as i64
            }
        },
        _ => return Err(Error::raised("TypeError")),
    };
    let stamp: libc::time_t = seconds;
    // SAFETY: localtime_r writes one tm for a valid time_t; tm is plain data.
    #[allow(unsafe_code)]
    let tm = unsafe {
        let mut tm: libc::tm = std::mem::zeroed();
        if libc::localtime_r(&stamp, &mut tm).is_null() {
            return Err(Error::raised("OverflowError"));
        }
        tm
    };
    Ok(format!(
        "{:04}-{:02}-{:02}",
        i64::from(tm.tm_year) + 1900,
        tm.tm_mon + 1,
        tm.tm_mday
    ))
}

/// What `recipe` returns: the resolved plan, the release manifest and the customer history.
pub type Recipe = (Value, Value, Value);

/// `recipe(c, candidate, p, t, review=False)`.
pub fn recipe(
    c: &mut Store,
    candidate: &Value,
    p: &Value,
    t: &Value,
    review: bool,
) -> Result<Recipe, Error> {
    let policy = item(p, "policy")?.clone();
    let ttl = get_or(&policy, "canary_seconds", json!(86400))?;
    require(
        ttl.as_i64()
            .is_some_and(|n| ttl.is_i64() && (1..=30 * 86400).contains(&n)),
        "invalid_canary_period",
        "",
    )?;
    let remote_canary = truthy(get(t, "canary")?) && truthy(get(&policy, "remote_target")?);
    require(
        !remote_canary || rollout::enabled(&policy)?,
        "unsupported_remote_canary",
        "",
    )?;
    let mut spec = resolved_plan(c, p, t, Some(candidate))?;
    let d = get_record(c, "deployment", item(p, "id")?)?;
    let previous = get(&d, "active")?.clone();
    let history = feed(c, item(p, "id")?, &json!("public"), &Value::Null)?;
    let (entries, reconciliation) = reconcile(c, p, candidate, &previous, review)?;
    if has(&reconciliation, "upstream")? {
        spec["review_only"] = json!(true);
    }
    let groups = super::delivery_review::resolve(c, p, t, candidate, &reconciliation, &previous)?;
    spec["prd_checks"] = groups.clone();
    let mut companions = Map::new();
    for r in dict(item(&reconciliation, "companions")?)?.values() {
        let ticket = c.need_value("ticket", item(r, "ticket")?)?;
        let key = record_id(item(r, "ticket")?)?;
        companions.insert(key, ticket_refinement_plan(c, p, &ticket)?);
    }
    spec["companions"] = Value::Object(companions);
    if has(&spec, "assurance")? {
        // Place checks over everything this release ships, including earlier unreleased landings,
        // and keep a surviving companion's acceptance observed before release.
        super::assurance::widen(c, p, t, candidate, &mut spec, &reconciliation)?;
    }
    let sequence = get_or(&d, "sequence", json!(0))?;
    let version = format!("1.{}.0", py::str(&py::add(&sequence, &json!(1))?));
    let date = local_date(item(candidate, "created")?)?;
    let mut notes = Vec::new();
    for entry in &entries {
        if is(item(entry, "audience")?, "public") {
            notes.push(item(entry, "note")?.clone());
        }
    }
    let mut record = json!({"version": version, "date": date, "notes": notes});
    let mut conformance = Map::new();
    for (k, v) in dict(&groups)? {
        conformance.insert(
            k.clone(),
            json!({
                "revision": item(v, "revision")?, "digest": item(v, "digest")?,
                "children": item(v, "children")?, "pending": item(v, "pending")?,
                "plan": hashed(item(v, "suite")?)?,
            }),
        );
    }
    let mut migrations = Vec::new();
    for m in c.all("schema")? {
        if same(item(&m, "project")?, item(p, "id")?) {
            migrations.push(json!({
                "id": item(&m, "id")?, "phase": item(&m, "phase")?, "revision": item(&m, "rev")?,
                "read": item(&m, "read")?,
            }));
        }
    }
    let intent = item(
        &c.need_value("attempt", item(candidate, "attempt")?)?,
        "intent",
    )?
    .clone();
    let mut manifest = json!({
        "schema": 1, "project": item(p, "id")?, "ticket": item(t, "id")?,
        "candidate": item(candidate, "id")?, "pins": item(candidate, "pins")?,
        "version": version, "date": date, "changes": entries, "reconciliation": reconciliation,
        "acceptance": ticket_refinement_fingerprint(t)?, "conformance": conformance,
        "previous": previous, "intent": intent, "policy": hashed(&policy)?,
        "serving_policy": serving_policy(&policy)?, "deployment": sequence,
        "config": get_or(&policy, "configuration", json!({}))?, "migrations": migrations,
    });
    if has(&spec, "preserved_assets")? {
        manifest["preserved_assets"] = item(&spec, "preserved_assets")?.clone();
        manifest["git_only"] = json!(true);
    }
    if has(&spec, "assurance")? {
        // Only the placement and settings: the manifest is part of the proof key.
        let a = item(&spec, "assurance")?;
        let mut summary = Map::new();
        for k in ["tier", "settings", "deferred", "blocking"] {
            summary.insert(k.into(), item(a, k)?.clone());
        }
        manifest["assurance"] = Value::Object(summary);
    }
    let exposure = rollout::plan(c, p, t, &spec, &previous)?;
    if truthy(&exposure) {
        manifest["rollout"] = exposure;
    }
    manifest["reproductions"] = super::economy_replay::gate(c, candidate)?;
    let service_only = !entries.is_empty()
        && entries
            .iter()
            .all(|v| is(item(v, "surface").unwrap_or(&Value::Null), "service"));
    if truthy(&previous)
        && service_only
        && !dict(item(&manifest, "reconciliation")?)?.contains_key("first_release")
    {
        // Preserve client identity only for a service-only deployment. A changed
        // client must earn a fresh rendered-verification result as a new build.
        let paths = list(item(item(&manifest, "reconciliation")?, "material")?)?;
        let client = paths.iter().any(|s| {
            let lower = crate::pylib::text::lower(s.as_str().unwrap_or_default());
            [".html", ".js", ".css", ".swift", ".kt", ".tsx", ".jsx"]
                .iter()
                .any(|e| lower.ends_with(e))
        });
        require(!client, "client_changed", "")?;
        let prior = item(&c.need_value("release", &previous)?, "manifest")?.clone();
        let client_version = get_or(&prior, "client_version", item(&prior, "version")?.clone())?;
        record["client_version"] = client_version.clone();
        manifest["client_version"] = client_version;
    }
    let mut history_all = vec![record];
    history_all.extend(history);
    Ok((spec, manifest, Value::Array(history_all)))
}

// ---- Requests, proofs and landing.

fn request_release(c: &mut Store, a: &Value) -> Result<Value, Error> {
    require(
        c.role == "owner" && get(a, "authorized")? == &json!(true),
        "denied",
        "",
    )?;
    const ALLOWED: &str = "project expected pins authorized id title acceptance verification budget rules dependencies risk max_attempts history";
    let allowed: Vec<&str> = ALLOWED.split(' ').collect();
    require(
        dict(a)?.keys().all(|k| allowed.contains(&k.as_str())),
        "invalid_release_request",
        "",
    )?;
    let p = c.need_value("project", item(a, "project")?)?;
    let expected = get(a, "expected")?;
    require(
        (expected.is_i64() || expected.is_u64()) && same(item(&p, "rev")?, expected),
        "stale_revision",
        "",
    )?;
    require(!truthy(get(&p, "preserved_assets")?), "git_review_only", "")?;
    let current = super::project_extend::unread(&p)?.is_empty()
        && truthy(item(&p, "mirrors")?)
        && same(get(a, "pins")?, &heads(&p)?);
    require(current, "stale_base", "")?;
    let mut release = json!({"pins": item(a, "pins")?, "revision": item(&p, "rev")?});
    if has(a, "history")? {
        let review = delivery_baseline_approved_archive(c, &p, item(a, "history")?)?;
        require(
            same(item(&review, "pins")?, item(a, "pins")?),
            "stale_base",
            "",
        )?;
        delivery_baseline_confirm_heads(c, &review)?;
        release["history"] = item(&review, "history")?.clone();
    }
    let mut fields = Map::new();
    for (k, v) in dict(a)? {
        if !matches!(k.as_str(), "expected" | "pins" | "history") {
            fields.insert(k.clone(), v.clone());
        }
    }
    fields
        .entry("title")
        .or_insert(json!("Release current verified sources"));
    fields
        .entry("acceptance")
        .or_insert(json!([REFINEMENT_RELEASE]));
    let mut names = keys(item(&p, "mirrors")?)?;
    names.sort();
    fields.insert(
        "scope".into(),
        json!(names.iter().map(|n| format!("{n}/**")).collect::<Vec<_>>()),
    );
    work_submit(c, &Value::Object(fields), &release)
}

/// `pin_current(c, t, slot)`: use the mirrors directly. No worktree, patch or branch is needed.
pub fn pin_current(c: &mut Store, t: &Value, slot: &Value) -> Result<Value, Error> {
    guard(c, item(t, "id")?, item(slot, "id")?)?;
    let pins = item(item(t, "release_request")?, "pins")?.clone();
    let p = c.need_value("project", item(t, "project")?)?;
    require(same(&pins, &heads(&p)?), "stale_base", "")?;
    let id = hashed(&json!([item(slot, "id")?, pins]))?[..32].to_string();
    put(
        c,
        "candidate",
        &json!(id),
        json!({
            "project": item(t, "project")?, "ticket": item(t, "id")?, "attempt": item(slot, "id")?,
            "bases": pins, "pins": pins, "changed": {}, "created": now(),
        }),
        &json!(0),
    )
}

/// `validate_source(c, cand, t, p)`.
pub fn validate_source(c: &mut Store, cand: &Value, t: &Value, p: &Value) -> Result<(), Error> {
    let request = get(t, "release_request")?;
    if truthy(request) {
        let ok = same(get(t, "candidate")?, item(cand, "id")?)
            && !truthy(item(cand, "changed")?)
            && same(item(cand, "bases")?, item(cand, "pins")?)
            && same(item(cand, "pins")?, item(request, "pins")?)
            && same(item(request, "pins")?, &heads(p)?);
        return require(ok, "stale_base", "");
    }
    let w = c.need_value("workspace", item(cand, "attempt")?)?;
    require(
        same(get(&w, "candidate")?, item(cand, "id")?) && !truthy(get(&w, "removed")?),
        "superseded",
        "",
    )?;
    validate(&w, Some(item(cand, "pins")?))
}

/// What `preflight` returns: ticket, project, plan, manifest, history and proof key.
pub type Preflight = (Value, Value, Value, Value, Value, Value);

/// `preflight(c, cand, review=False)`.
pub fn preflight(c: &mut Store, cand: &Value, review: bool) -> Result<Preflight, Error> {
    let t = guard(c, item(cand, "ticket")?, item(cand, "attempt")?)?;
    let p = c.need_value("project", item(&t, "project")?)?;
    require(
        review || !(truthy(get(&p, "preserved_assets")?) || truthy(get(&t, "review_target")?)),
        "git_review_only",
        "",
    )?;
    validate_source(c, cand, &t, &p)?;
    // A landing goes by what is really there.
    let assumed = if review { cand.clone() } else { json!({}) };
    let (spec, manifest, history) =
        super::delivery_stack::assumed(c, &assumed, |c| recipe(c, cand, &p, &t, review))?;
    let key = super::delivery_stack::key(&t, &spec, &manifest, &history)?;
    Ok((t, p, spec, manifest, history, key))
}

/// `report(c, candidate, key, landed)`: the stored passing proof for exactly this key, if it still
/// counts. What has `landed` goes on, even when the machine that checked it may not any more.
pub fn report(c: &mut Store, candidate: &Value, key: &Value, landed: bool) -> Result<Value, Error> {
    let run = c.need_value("proof", candidate)?;
    require(
        truthy(item(&run, "passed")?)
            && same(item(&run, "key")?, key)
            && is(item(&run, "verifier")?, &c.instance)
            && (landed || super::reach::trusted(c, &super::reach::results(&run)?)?),
        "proof_required",
        "",
    )?;
    for reference in list(item(&run, "evidence")?)? {
        read_ref(c, &reference)?;
    }
    let project = c.need_value("project", item(&run, "project")?)?;
    require(
        !delivery_readiness_failed(c, &project)?,
        READINESS_FAILURE,
        "",
    )?;
    let contract = delivery_readiness_contract(item(&project, "policy")?)?;
    delivery_readiness_confirm(c, &run, &contract)?;
    Ok(run)
}

/// `list(dict.fromkeys([*first, *second]))`.
fn ordered_union(first: &Value, second: &Value) -> Result<Vec<Value>, Error> {
    let mut out: Vec<Value> = Vec::new();
    for v in list(first)?.into_iter().chain(list(second)?) {
        py::hashable(&v)?;
        if !out.iter().any(|o| same(o, &v)) {
            out.push(v);
        }
    }
    Ok(out)
}

/// `run.setdefault(key, []).append(value)` and friends on a run held as a JSON object.
fn append(run: &mut Value, key: &str, value: Value) -> Result<(), Error> {
    let map = run
        .as_object_mut()
        .ok_or_else(|| Error::raised("TypeError"))?;
    match map.entry(key.to_string()).or_insert_with(|| json!([])) {
        Value::Array(items) => {
            items.push(value);
            Ok(())
        }
        _ => Err(Error::raised("AttributeError")),
    }
}

/// `verify_batch(c, p, candidate, run)`: probe unsafe prefixes before CAS and isolate interaction
/// failures.
fn verify_batch(c: &mut Store, p: &Value, candidate: &Value, run: &mut Value) -> Result<(), Error> {
    let policy = item(p, "policy")?.clone();
    let changed = item(candidate, "changed")?.clone();
    let order: Vec<Value> = ordered_union(&get_or(&policy, "landing_order", json!([]))?, &changed)?
        .into_iter()
        .filter(|n| py::within(&changed, n).unwrap_or(false))
        .collect();
    if order.len() < 2 {
        return Ok(());
    }
    let mut commands = list(item(item(run, "plan")?, "commands")?)?;
    let mut failed: Vec<Value> = Vec::new();
    for x in list(item(run, "tests")?)? {
        if is(item(&x, "state")?, "failed") {
            let rule = item(&x, "rule")?.clone();
            py::hashable(&rule)?;
            if !failed.iter().any(|f| same(f, &rule)) {
                failed.push(rule);
            }
        }
    }
    if failed.is_empty() && !truthy(get(&policy, "landing_order")?) {
        return Ok(());
    }
    let subsets: Vec<Vec<Value>> = if !failed.is_empty() {
        // Hold all unchanged consumers constant. A failure confined to the
        // combination is different from a failure in one arm.
        let mut kept = Vec::new();
        for x in commands {
            let id = item(&x, "id")?;
            if failed.iter().any(|f| same(f, id)) {
                kept.push(x);
            }
        }
        commands = kept;
        order.iter().map(|n| vec![n.clone()]).collect()
    } else {
        let mut kept = Vec::new();
        for x in commands {
            if truthy(&get_or(&x, "compatibility", json!(true))?) {
                kept.push(x);
            }
        }
        commands = kept;
        (1..order.len()).map(|i| order[..i].to_vec()).collect()
    };
    require(
        !commands.is_empty() && subsets.len() <= 16,
        "batch_review_required",
        "",
    )?;
    run["intermediate"] = json!([]);
    let plan = item(run, "plan")?.clone();
    let probe = |c: &mut Store, run: &mut Value, subset: &[Value]| -> Result<bool, Error> {
        let mut pins = dict(item(candidate, "bases")?)?.clone();
        for name in subset {
            let name_s = text(name)?;
            pins.insert(
                name_s.into(),
                item(item(candidate, "pins")?, name_s)?.clone(),
            );
        }
        let pins = Value::Object(pins);
        let files = source(p, &pins)?;
        let mut checks_run = Vec::new();
        let mut artifact = String::new();
        for command in &commands {
            let components = get_or(command, "components", pins.clone())?;
            let mut chosen = Vec::new();
            for (k, mode, data) in &files {
                let head = k.split_once('/').map_or(k.as_str(), |(h, _)| h);
                if py::within(&components, &json!(head))? {
                    chosen.push((k.clone(), *mode, data.clone()));
                }
            }
            artifact = c.blob(&checks::tar(&chosen)?)?;
            append(run, "evidence", json!(artifact))?;
            append(run, "private_evidence", json!(artifact))?;
            let path = c.home.join("artifacts").join(&artifact);
            let place = get(run, "place")?.clone();
            let mut check =
                super::execution::run_at(c, &plan, &path, &policy, command, None, &place)?;
            check["artifact"] = json!(artifact);
            let log = match check.as_object_mut().and_then(|m| m.shift_remove("log")) {
                Some(Value::String(s)) => s,
                Some(_) => return Err(Error::raised("AttributeError")),
                None => return Err(Error::raised("KeyError")),
            };
            let log_ref = c.blob(log.as_bytes())?;
            check["log_ref"] = json!(log_ref);
            append(run, "evidence", json!(log_ref))?;
            checks_run.push(check);
        }
        let mut passed = true;
        for t in &checks_run {
            if !is(item(t, "state")?, "passed") {
                passed = false;
                break;
            }
        }
        append(
            run,
            "intermediate",
            json!({
                "components": subset, "pins": pins, "artifact": artifact, "passed": passed,
                "checks": checks_run,
            }),
        )?;
        Ok(passed)
    };
    for subset in &subsets {
        let passed = probe(c, run, subset)?;
        if failed.is_empty() {
            let names: Vec<String> = subset.iter().map(py::str).collect();
            require(passed, "unsafe_landing_order", &names.join(", "))?;
        }
    }
    if failed.is_empty() {
        return Ok(());
    }
    let outcomes = |run: &Value| -> Result<Vec<Value>, Error> { list(item(run, "intermediate")?) };
    let interaction = outcomes(run)?
        .iter()
        .all(|x| truthy(x.get("passed").unwrap_or(&Value::Null)));
    run["isolation"] = json!(if interaction {
        "interaction"
    } else {
        "individual failure or inconclusive"
    });
    if interaction && outcomes(run)?.len() < 16 && probe(c, run, &[])? {
        // Bisect, then try single removals when neither half fails alone.
        // Never accept a broken instrument as evidence of a smaller cause.
        let mut suspect = order.clone();
        let mut seen: Vec<Value> = outcomes(run)?
            .iter()
            .map(|x| item(x, "components").cloned())
            .collect::<Result<_, _>>()?;
        let failed_rules = |run: &Value| -> Result<Vec<Value>, Error> {
            let last = outcomes(run)?.last().cloned().unwrap_or(Value::Null);
            let mut rules: Vec<Value> = Vec::new();
            for v in list(item(&last, "checks")?)? {
                if is(item(&v, "state")?, "failed") {
                    let rule = item(&v, "rule")?.clone();
                    if !rules.iter().any(|r| same(r, &rule)) {
                        rules.push(rule);
                    }
                }
            }
            Ok(rules)
        };
        while suspect.len() > 2 && outcomes(run)?.len() < 16 {
            let half = suspect.len() / 2;
            let mut options = vec![suspect[..half].to_vec(), suspect[half..].to_vec()];
            for i in 0..suspect.len() {
                let mut o = suspect[..i].to_vec();
                o.extend_from_slice(&suspect[i + 1..]);
                options.push(o);
            }
            let mut narrowed = false;
            for subset in options {
                let key = json!(subset);
                if seen.iter().any(|s| same(s, &key)) || outcomes(run)?.len() >= 16 {
                    continue;
                }
                seen.push(key);
                probe(c, run, &subset)?;
                let rules = failed_rules(run)?;
                let equal = rules.len() == failed.len()
                    && rules.iter().all(|r| failed.iter().any(|f| same(f, r)));
                if equal {
                    suspect = subset;
                    narrowed = true;
                    break;
                }
            }
            if !narrowed {
                break;
            }
        }
        let mut sorted_failed = failed.clone();
        sorted_failed.sort_by(|a, b| py::cmp(a, b).unwrap_or(std::cmp::Ordering::Equal));
        run["suspect"] = json!({
            "components": suspect, "failed": sorted_failed, "base": item(candidate, "bases")?,
            "bounded": outcomes(run)?.len() >= 16, "action": "repair before integration",
        });
    }
    Ok(())
}

/// Pinned files as `source` returns them: `(name, mode, bytes)`.
type SourceFiles = Vec<(String, i64, Vec<u8>)>;

/// `{path: files.get(path)}` for the acceptance criteria's paths.
type Authored = Vec<(String, Option<(i64, Vec<u8>)>)>;

/// `except (Error, OSError, ValueError)` in `verify`.
fn verification_caught(e: &Error) -> bool {
    py::is_error(e) || py::raised(e, "OSError") || py::raised(e, "ValueError")
}

/// `all(r["state"] == "passed" for r in run["tests"])`.
fn all_passed(run: &Value) -> Result<bool, Error> {
    for r in list(item(run, "tests")?)? {
        if !is(item(&r, "state")?, "passed") {
            return Ok(false);
        }
    }
    Ok(true)
}

/// `files[name] = (mode, data)` on an ordered file map.
fn set_file(files: &mut Vec<(String, i64, Vec<u8>)>, name: &str, mode: i64, data: Vec<u8>) {
    match files.iter_mut().find(|f| f.0 == name) {
        Some(f) => {
            f.1 = mode;
            f.2 = data;
        }
        None => files.push((name.to_string(), mode, data)),
    }
}

fn body(files: &[(String, i64, Vec<u8>)]) -> super::quality::Files {
    files
        .iter()
        .map(|(k, _, d)| (k.clone(), d.clone()))
        .collect()
}

/// `verify(c, a)`: `check.run`.
fn verify(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let cid = item(a, "candidate")?.clone();
    let cand = c.need_value("candidate", &cid)?;
    if !cid.is_string() {
        return Err(Error::new(FALLBACK, "non-text candidate id"));
    }
    let (t, p, spec, manifest, history, key) = preflight(c, &cand, true)?;
    let policy = item(&p, "policy")?.clone();
    if has(&spec, "execution")? {
        require(
            truthy(item(item(&spec, "execution")?, "selected")?),
            "execution_requirements",
            "",
        )?;
    }
    let old = get_record(c, "proof", &cid)?;
    if !truthy(get(a, "fresh")?)
        && same(get(&old, "key")?, &key)
        && truthy(item(&old, "passed")?)
        && !delivery_readiness_failed(c, &p)?
        && super::reach::trusted(c, &super::reach::results(&old)?)?
    {
        let proof = report(c, &cid, &key, false)?;
        return Ok(with(&proof, json!({"cached": true})));
    }
    let running = |v: &Value| is(get(v, "state").unwrap_or(&Value::Null), "running");
    if running(&old) {
        let stale = py::lt(
            &py::add(item(&old, "updated")?, &json!(600))?,
            &json!(now()),
        )?;
        require(stale, "busy", "")?;
    }
    let admitted = match &c.admitted {
        Some(Value::Array(pair)) if pair.len() == 2 && same(&pair[0], &cid) => {
            Some(pair[1].clone())
        }
        _ => None,
    };
    let place = super::work::check_where(c, &t, Some(&json!(now())), admitted.as_ref(), None)?;
    require(truthy(&place), "ci_capacity", "")?;
    let started = monotonic();
    let mut run = json!({
        "state": "running", "passed": false, "verifier": c.instance, "key": key, "plan": spec,
        "candidate": cid, "project": item(&p, "id")?, "ticket": item(&t, "id")?,
        "ticket_version": get_or(&t, "version", json!(0))?, "start": now(), "run": uid(),
        "cached": false, "evidence": [],
    });
    if !is(&place, "local") {
        run["place"] = place;
    }
    let slot = c.need_value("attempt", item(&cand, "attempt")?)?;
    if running(&old) {
        let current = work_pending_check(c, &t, &slot, &cid)?;
        require(same(&current, &old), "busy", "")?;
        let stopped = with(
            &old,
            json!({"state": "interrupted", "passed": false, "reason": "superseded", "interrupted_at": now()}),
        );
        put(c, "verification", item(&old, "run")?, stopped, &json!(0))?;
    }
    let direct = get_or(&slot, "direct_checks", json!({}))?;
    if !same(get(&t, "candidate")?, &cid) || py::within(&direct, &cid)? {
        // A direct caller can check several candidates without promoting
        // any of them to the ticket. Bind these runs to the active lease.
        let mut by_candidate = dict(&direct)?.clone();
        by_candidate.insert(record_id(&cid)?, item(&run, "run")?.clone());
        put(
            c,
            "attempt",
            item(&slot, "id")?,
            with(&slot, json!({"direct_checks": by_candidate})),
            item(&slot, "rev")?,
        )?;
    }
    super::check_placement::bind(c, &run, &old)?;
    let started_proof = put(
        c,
        "proof",
        &cid,
        run.clone(),
        &get_or(&old, "rev", json!(0))?,
    )?;
    c.checkpoint()?;
    let outcome = verify_steps(c, a, &cid, &cand, &t, &p, manifest, history, &key, &mut run);
    if let Err(e) = outcome {
        if !verification_caught(&e) {
            return Err(e);
        }
        let reason = if py::is_error(&e) {
            e.code.clone()
        } else {
            "verification_error".to_string()
        };
        // A changed verifier or intent invalidates evidence. Never ask a worker to fix the product for it.
        let unavailable = [
            "service_unavailable",
            "executor_unavailable",
            "pack_unavailable",
            "superseded",
            "stale_intent",
            "stale_policy",
            "unconfirmed_guest",
            "execution_requirements",
            "private_docker_required",
            "budget_exhausted",
            "artifact_changed",
            "artifact_corrupt",
            "missing_artifact",
            "untrusted_cache",
            "evidence_unavailable",
            "worker_lost",
            READINESS_FAILURE,
        ];
        let state = if unavailable.contains(&reason.as_str()) {
            "unavailable"
        } else {
            "failed"
        };
        let message = py::slice(e.text(), None, Some(1200));
        run["state"] = json!(state);
        run["reason"] = json!(reason);
        run["message"] = json!(message);
    }
    let lost = is(get(&run, "reason")?, "worker_lost");
    if truthy(get(&run, "place")?) {
        let mut elsewhere = lost;
        if !elsewhere {
            for x in super::reach::results(&run)? {
                if truthy(get(&x, "place")?) && !truthy(get(&x, "cached")?) {
                    elsewhere = true;
                    break;
                }
            }
        }
        if elsewhere {
            let place = item(&run, "place")?.clone();
            let (reason, message) = if lost {
                (
                    Some(text(item(&run, "reason")?)?.to_string()),
                    py::str(item(&run, "message")?),
                )
            } else {
                (None, String::new())
            };
            super::reach::settle(
                c,
                &place,
                reason.as_deref(),
                &message,
                Some(item(&p, "id")?),
            )?;
        }
    }
    require(
        same(
            item(&c.need_value("proof", &cid)?, "rev")?,
            item(&started_proof, "rev")?,
        ),
        "superseded",
        "",
    )?;
    delivery_scope_retain(c, &mut run)?;
    run["seconds"] = json!(monotonic() - started);
    put(
        c,
        "verification",
        item(&run, "run")?,
        run.clone(),
        &Value::Null,
    )?;
    delivery_readiness_record(c, &run, &policy)?;
    put(c, "proof", &cid, run, &Value::Null)
}

/// The body of `verify`'s `try` block.
#[allow(clippy::too_many_arguments)]
fn verify_steps(
    c: &mut Store,
    a: &Value,
    cid: &Value,
    cand: &Value,
    t: &Value,
    p: &Value,
    mut manifest: Value,
    history: Value,
    key: &Value,
    run: &mut Value,
) -> Result<(), Error> {
    let policy = item(p, "policy")?.clone();
    let spec = item(run, "plan")?.clone();
    let missing = item(item(&spec, "environment")?, "missing")?;
    require(!truthy(missing), READINESS_FAILURE, &canon(missing)?)?;
    let conflicts = item(&spec, "conflicts")?;
    require(!truthy(conflicts), "control_conflict", &py::str(conflicts))?;
    let mut files = source(p, item(cand, "pins")?)?;
    let assertions = list(item(item(&spec, "acceptance")?, "criteria")?)?;
    let mut paths: BTreeSet<String> = BTreeSet::new();
    for row in &assertions {
        if has(row, "path")? {
            paths.insert(text(item(row, "path")?)?.to_string());
        }
    }
    let authored: Authored = paths
        .iter()
        .map(|path| {
            let found = files
                .iter()
                .find(|f| f.0 == *path)
                .map(|f| (f.1, f.2.clone()));
            (path.clone(), found)
        })
        .collect();
    if truthy(item(item(&spec, "quality")?, "packs")?) {
        let result = super::quality::scan(
            c,
            p,
            &body(&files),
            item(cand, "pins")?,
            item(cand, "bases")?,
            &json!("history"),
            cid,
            false,
            false,
        )?;
        run["quality"] = item(&result, "id")?.clone();
        append(run, "evidence", item(&result, "report")?.clone())?;
        let blocking = item(&result, "blocking")?;
        if truthy(blocking) {
            let findings: Vec<Value> = list(blocking)?.into_iter().take(40).collect();
            let first = py::str(&findings[0]);
            run["findings"] = json!(findings);
            return Err(Error::new("quality_failure", first));
        }
    }
    let mut scan = checks::scan(&files, &policy)?;
    let old = inherited(p, &files, &mut scan, item(cand, "bases")?, &policy)?;
    scan["inherited"] = json!(old);
    let blob = c.blob(canon(&scan)?.as_bytes())?;
    append(run, "evidence", json!(blob))?;
    let findings = list(item(&scan, "findings")?)?;
    run["findings"] = json!(findings.iter().take(40).cloned().collect::<Vec<_>>());
    run["inherited"] = json!(old.iter().take(40).cloned().collect::<Vec<_>>());
    run["inherited_count"] = json!(old.len());
    if !findings.is_empty() {
        return Err(Error::new("static_failure", py::str(&findings[0])));
    }
    // Source comparisons must never see candidate-only release history or generated assets.
    let mut compare = false;
    for cmd in list(item(&spec, "commands")?)? {
        if py::within(&cmd, &json!("compare_paths"))? {
            compare = true;
            break;
        }
    }
    let sources = if compare { Some(files.clone()) } else { None };
    let history_text = canon(&history)?;
    if truthy(item(&spec, "browser")?) {
        let template = std::fs::read_to_string(c.root.join("engine/delivery_history.js"))
            .map_err(|e| os_err(&e))?;
        let script = template
            .replace("__MW_HISTORY__", &history_text)
            .into_bytes();
        manifest["script"] = json!(sha256_hex(&script));
        set_file(&mut files, "app/millwright.js", 0o644, script);
    }
    set_file(
        &mut files,
        "MILLWRIGHT-RELEASE.json",
        0o644,
        history_text.into_bytes(),
    );
    let artifact = c.blob(&checks::tar(&files)?)?;
    manifest["artifact"] = json!(artifact);
    manifest["inventory"] = item(&scan, "inventory")?.clone();
    let mut evidence = list(item(run, "evidence")?)?;
    evidence.push(json!(artifact));
    run["manifest"] = manifest;
    run["evidence"] = json!(evidence);
    run["tests"] = json!([]);
    // Accepting external history needs a new candidate run, even for unchanged components.
    let fresh = truthy(get(a, "fresh")?)
        || has(item(item(run, "manifest")?, "reconciliation")?, "archive")?
        || truthy(item(item(&spec, "environment")?, "active")?);
    let planned = delivery_scope_authorize(c, run, &files, &policy, fresh, sources.as_deref())?;
    let mut checked = truthy(item(&spec, "commands")?)
        || truthy(item(&spec, "remote")?)
        || get(&policy, "static_only")? == &json!(true);
    if !checked {
        for group in dict(item(&spec, "prd_checks")?)?.values() {
            if !truthy(item(group, "pending")?) {
                checked = true;
                break;
            }
        }
    }
    require(checked, "missing_check", "register protected checks")?;
    c.unlock()?;
    let unlocked = (|| -> Result<Option<SourceFiles>, Error> {
        let mut before = None;
        if !paths.is_empty() && !truthy(get(t, "release_request")?) {
            // Read only the selected base blobs outside the writer transaction.
            let include: HashSet<String> = paths.iter().cloned().collect();
            before = Some(delivery_inputs::source(
                p,
                item(cand, "bases")?,
                &mut git_fn,
                Some(&include),
            )?);
        }
        let path = c.home.join("artifacts").join(&artifact);
        delivery_scope_execute(c, run, &policy, &planned, sources.as_deref())?;
        verify_batch(c, p, cand, run)?;
        if truthy(item(&spec, "browser")?) && all_passed(run)? {
            let script = text(item(item(run, "manifest")?, "script")?)?.to_string();
            let root = c.root.clone();
            run["integrated"] = checks::integrated(&root, &path, &policy, t, &history, &script)?;
        }
        if all_passed(run)? {
            let groups = item(&spec, "prd_checks")?.clone();
            super::delivery_review::evaluate(c, &path, p, run, &groups)?;
        }
        Ok(before)
    })();
    c.lock()?;
    let before = unlocked?;
    let (t2, _, spec2, manifest2, history2, latest) = preflight(c, cand, true)?;
    // A ticket below may have landed in the meantime, as foreseen.
    let foreseen = super::delivery_stack::foreseen(c, cand, &t2, &spec2, &manifest2, &history2)?;
    require(same(&latest, key) || same(&foreseen, key), "superseded", "")?;
    super::delivery_review::record(c, p, t, run)?;
    if all_passed(run)? {
        delivery_readiness_seal(c, run)?;
    }
    for remote in list(item(&spec, "remote")?)? {
        if all_passed(run)? {
            let manifest = item(run, "manifest")?.clone();
            let verdict = transport_attest(c, p, &remote, &manifest, false)?;
            append(run, "tests", verdict)?;
        }
    }
    let review = get_or(&policy, "review", json!({}))?;
    let mut claims = list(item(t, "acceptance")?)?;
    claims.extend(list(&get_or(t, "requirements", json!([]))?)?);
    claims.extend(list(&get_or(t, "exclusions", json!([]))?)?);
    let mut required: Vec<Value> = Vec::new();
    let bindings = get_or(&review, "bindings", json!({}))?;
    for claim in &claims {
        py::hashable(claim)?;
        let bound = claim
            .as_str()
            .and_then(|k| bindings.as_object().and_then(|m| m.get(k)))
            .cloned()
            .unwrap_or(Value::Null);
        if !bindings.is_object() {
            return Err(Error::raised("AttributeError"));
        }
        require_v(
            truthy(&bound) || !truthy(get(&review, "require_bindings")?),
            "unbound_claim",
            claim,
        )?;
        if truthy(&bound) {
            required.extend(list(&bound)?);
        }
    }
    let mut observed: Vec<Value> = Vec::new();
    for r in list(item(run, "tests")?)? {
        if is(item(&r, "state")?, "passed") {
            observed.push(item(&r, "rule")?.clone());
        }
    }
    let integrated = get(run, "integrated")?.clone();
    if truthy(&integrated) {
        observed.push(json!("browser"));
        observed.push(item(&integrated, "scenario")?.clone());
    }
    let mut changed: Vec<String> = Vec::new();
    for (repo, names) in dict(item(cand, "changed")?)? {
        for path in list(names)? {
            changed.push(format!("{repo}/{}", text(&path)?));
        }
    }
    let mut excluded: Vec<String> = Vec::new();
    let protected = list(&get_or(&review, "protected", json!([]))?)?;
    for path in &changed {
        for pattern in &protected {
            if py::fnmatch::fnmatchcase(path, text(pattern)?)? {
                excluded.push(path.clone());
            }
        }
    }
    let set_of = |items: &[Value]| -> Result<BTreeSet<String>, Error> {
        items
            .iter()
            .map(|v| {
                py::hashable(v)?;
                Ok(py::str(v))
            })
            .collect()
    };
    let required_set = set_of(&required)?;
    let observed_set = set_of(&observed)?;
    let unverified: Vec<String> = required_set.difference(&observed_set).cloned().collect();
    run["review"] = json!({
        "accepted": observed, "unverified": unverified, "excluded": excluded,
        "changes": changed, "scope": item(t, "scope")?, "claims": claims,
    });
    if has(&spec, "deferred")? {
        // Placement normally keeps bound checks blocking. Count any remaining one as deferred debt.
        let mut deferred = BTreeSet::new();
        for x in list(item(&spec, "deferred")?)? {
            deferred.insert(py::str(item(&x, "id")?));
        }
        let kept: Vec<String> = required_set.intersection(&deferred).cloned().collect();
        let open: Vec<String> = unverified
            .iter()
            .filter(|u| !deferred.contains(*u))
            .cloned()
            .collect();
        run["review"]["deferred"] = json!(kept);
        run["review"]["unverified"] = json!(open);
    }
    ticket_refinement_review(c, run, &files, t, &observed, before.as_deref(), &authored)?;
    let manifest = item(run, "manifest")?.clone();
    let scenario = get(&integrated, "scenario")
        .ok()
        .cloned()
        .unwrap_or(Value::Null);
    for change in list(item(&manifest, "changes")?)? {
        let mut covered = true;
        for rule in list(item(&change, "checks")?)? {
            if !observed.iter().any(|o| same(o, &rule)) {
                covered = false;
            }
        }
        let journey = item(&change, "journey")?;
        let ok = covered && (!truthy(journey) || same(&scenario, journey));
        require_v(ok, "unverified_note", item(&change, "id")?)?;
    }
    require(
        excluded.is_empty(),
        "protected_change",
        &py::str(&json!(excluded)),
    )?;
    let unverified = item(item(run, "review")?, "unverified")?.clone();
    require(
        !truthy(&unverified),
        "incomplete_coverage",
        &py::str(&unverified),
    )?;
    let mut state = json!("passed");
    for r in list(item(run, "tests")?)? {
        let s = item(&r, "state")?;
        if !is(s, "passed") {
            state = s.clone();
            break;
        }
    }
    run["passed"] = json!(is(&state, "passed"));
    run["state"] = state;
    Ok(())
}

/// `disclosure(t, p, cand, proof)`: the review package for a landing.
pub fn disclosure(t: &Value, p: &Value, cand: &Value, proof: &Value) -> Result<Value, Error> {
    let mut result = json!({
        "ticket": item(t, "id")?, "claims": item(t, "acceptance")?, "scope": item(t, "scope")?,
        "risk": item(t, "risk")?, "dependencies": item(t, "dependencies")?,
        "rollback": item(t, "recovery")?, "evidence": item(proof, "run")?,
        "pins": item(cand, "pins")?,
    });
    if truthy(get(p, "preserved_assets")?) {
        result["preserved_assets"] = super::quality_assets::summary(item(p, "preserved_assets")?)?;
        result["git_only"] = json!(true);
    }
    let plan = get_or(proof, "plan", json!({}))?;
    if truthy(get(&plan, "review_only")?) {
        let reconciliation = item(item(proof, "manifest")?, "reconciliation")?;
        let mut pins = Map::new();
        for (k, v) in dict(&get_or(reconciliation, "upstream", json!({}))?)? {
            pins.insert(k.clone(), item(v, "pin")?.clone());
        }
        result["review_only"] = json!(true);
        result["upstream"] = Value::Object(pins);
        return Ok(result);
    }
    let order = ordered_union(
        &get_or(item(p, "policy")?, "landing_order", json!([]))?,
        item(cand, "changed")?,
    )?;
    let exposure = get(item(proof, "manifest")?, "rollout")?.clone();
    let mut rollout_entry = Map::new();
    rollout_entry.insert(
        "canary".into(),
        json!(truthy(get(t, "canary")?) || truthy(&exposure)),
    );
    rollout_entry.insert("order".into(), json!(order));
    if truthy(&exposure) {
        for (k, v) in dict(&exposure)? {
            if matches!(k.as_str(), "canary" | "order" | "requires") {
                return Err(Error::raised("TypeError"));
            }
            rollout_entry.insert(k.clone(), v.clone());
        }
    }
    rollout_entry.insert(
        "requires".into(),
        json!(["verified combination", "signed staging", "target readback"]),
    );
    result["rollout"] = Value::Object(rollout_entry);
    Ok(result)
}

fn land(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let cand = c.need_value("candidate", item(a, "candidate")?)?;
    let (t, p, _, _, _, key) = preflight(c, &cand, false)?;
    require(
        !(truthy(get(&t, "experiment")?) && truthy(get(a, "defer_release")?)),
        "exposure_denied",
        "",
    )?;
    let cand_id = item(&cand, "id")?.clone();
    let mut waiver = Value::Null;
    let current = heads(&p)?;
    let proof = if truthy(get(a, "exception")?) {
        waiver = c.need_value("exception", &cand_id)?;
        let proof = c.need_value("proof", &cand_id)?;
        let ok = c.role == "owner"
            && same(item(a, "exception")?, item(&waiver, "run")?)
            && same(item(&waiver, "run")?, item(&proof, "run")?)
            && py::lt(&json!(now()), item(&waiver, "expires")?)?
            && same(item(&proof, "key")?, &key)
            && !truthy(item(&proof, "passed")?)
            && !truthy(get(&proof, "reason")?)
            && one_of(
                item(&proof, "state")?,
                &["failed", "skipped", "inconclusive", "unavailable"],
            )
            && !truthy(get(a, "defer_release")?)
            && c.get_value("pr", &cand_id)?.is_none_or(|v| !truthy(&v));
        require(ok, "invalid_exception", "")?;
        for reference in list(item(&proof, "evidence")?)? {
            read_ref(c, &reference)?;
        }
        proof
    } else {
        // An interrupted landing goes on with the proof it began with. Its record comes before the
        // first move, so the record alone does not show that anything has landed.
        let pr = get_record(c, "pr", &cand_id)?;
        let began = same(
            get(&pr, "verified_run")?,
            item(&c.need_value("proof", &cand_id)?, "run")?,
        );
        let mut moved = false;
        if began {
            for n in list(item(&cand, "changed")?)? {
                let n = record_id(&n)?;
                if same(item(&current, &n)?, item(item(&cand, "pins")?, &n)?) {
                    moved = true;
                    break;
                }
            }
        }
        report(c, &cand_id, &key, began && moved)?
    };
    require(
        !truthy(get(&proof, "pending_prd")?) || get(a, "defer_release")? == &json!(true),
        "incomplete_prd",
        "",
    )?;
    let mut unresolved = Vec::new();
    for x in c.all("pr")? {
        if same(item(&x, "project")?, item(&p, "id")?)
            && is(item(&x, "state")?, "exception")
            && !same(item(&x, "id")?, &cand_id)
        {
            unresolved.push(item(&x, "id")?.clone());
        }
    }
    require(
        unresolved.is_empty(),
        "outstanding_exception",
        &py::str(&json!(unresolved)),
    )?;
    for (n, base) in dict(item(&cand, "bases")?)? {
        let now_at = item(&current, n)?;
        require(
            same(now_at, base) || same(now_at, item(item(&cand, "pins")?, n)?),
            "stale_base",
            n,
        )?;
    }
    let order = ordered_union(
        &get_or(item(&p, "policy")?, "landing_order", json!([]))?,
        item(&cand, "changed")?,
    )?;
    let mut pr = disclosure(&t, &p, &cand, &proof)?;
    for (k, v) in dict(&code_review_gate(c, &p, &cand)?)? {
        if pr.as_object().is_some_and(|m| m.contains_key(k))
            || matches!(
                k.as_str(),
                "project" | "evidence" | "verified_run" | "exception" | "state"
            )
        {
            return Err(Error::raised("TypeError"));
        }
        pr[k] = v.clone();
    }
    pr["project"] = item(&p, "id")?.clone();
    pr["evidence"] = item(&proof, "evidence")?.clone();
    pr["verified_run"] = if waiver.is_null() {
        item(&proof, "run")?.clone()
    } else {
        Value::Null
    };
    pr["exception"] = waiver.clone();
    pr["state"] = json!("landing");
    put(c, "pr", &cand_id, pr.clone(), &Value::Null)?;
    c.checkpoint()?;
    for n in &order {
        let changed = py::within(item(&cand, "changed")?, n)?;
        if !changed {
            continue;
        }
        let n = text(n)?;
        let pin = item(item(&cand, "pins")?, n)?.clone();
        if same(item(&current, n)?, &pin) {
            continue;
        }
        guard(c, item(&cand, "ticket")?, item(&cand, "attempt")?)?;
        code_review_confirm(c, &p, &pr)?;
        let message = format!("Integrate {}", text(item(&t, "id")?)?);
        let reference = format!("refs/heads/{}", text(item(&p, "branch")?)?);
        git(
            text(item(mirrors(&p)?, n)?)?,
            &[
                "update-ref",
                "-m",
                &message,
                &reference,
                text(&pin)?,
                text(item(item(&cand, "bases")?, n)?)?,
            ],
        )?;
        c.event(
            "land",
            &record_id(&cand_id)?,
            &json!({"component": n, "sha": pin}),
        )?;
        c.checkpoint()?;
    }
    require(
        same(&heads(&p)?, item(&cand, "pins")?),
        "integration_race",
        "",
    )?;
    code_review_confirm(c, &p, &pr)?;
    // Rebind the integrated Git refs and evidence to the exact checked
    // combination after interruption or a partially resumed landing.
    if waiver.is_null() {
        let key = preflight(c, &cand, false)?.5;
        let integrated = report(c, &cand_id, &key, true)?;
        require(
            same(item(&integrated, "run")?, item(&proof, "run")?)
                && same(item(item(&integrated, "manifest")?, "pins")?, &heads(&p)?),
            "integration_race",
            "",
        )?;
    } else {
        return put(
            c,
            "pr",
            &cand_id,
            with(&pr, json!({"state": "exception", "promotion": false})),
            &Value::Null,
        );
    }
    if !truthy(get(&proof, "pending_prd")?) {
        put(
            c,
            "verified",
            item(&p, "id")?,
            json!({"candidate": cand_id, "pins": item(&cand, "pins")?, "verification": item(&proof, "run")?}),
            &Value::Null,
        )?;
    }
    let result = put(
        c,
        "pr",
        &cand_id,
        with(&pr, json!({"state": "landed"})),
        &Value::Null,
    )?;
    if truthy(get(a, "defer_release")?) {
        let slot = c.need_value("attempt", item(&cand, "attempt")?)?;
        work_finish(
            c,
            &slot,
            "integrated",
            "awaiting combined release",
            &json!({"candidate": cand_id, "evidence": item(&proof, "evidence")?}),
        )?;
    }
    Ok(result)
}

// ---- Signed releases and targets.

/// `checks.cmd(*args)` with its defaults (60 seconds, inherited environment, checked).
fn openssl(args: &[String]) -> Result<(i64, String), Error> {
    let mut all = vec!["openssl".to_string()];
    all.extend(args.iter().cloned());
    checks::cmd(&all, b"", 60.0, None, true, None)
}

/// `sign(c, manifest)`: an Ed25519 signature by the controller's release key.
pub fn sign(c: &mut Store, manifest: &Value) -> Result<Value, Error> {
    let key = c.home.join("keys").join("release.pem");
    let public = c.home.join("release.pub");
    if !exists(&key) {
        openssl(&[
            "genpkey".into(),
            "-algorithm".into(),
            "ED25519".into(),
            "-out".into(),
            path_text(&key),
        ])?;
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&key, std::fs::Permissions::from_mode(0o600))
            .map_err(|e| os_err(&e))?;
    }
    openssl(&[
        "pkey".into(),
        "-in".into(),
        path_text(&key),
        "-pubout".into(),
        "-out".into(),
        path_text(&public),
    ])?;
    let fingerprint = c.blob(&read_bytes(&public)?)?;
    put(
        c,
        "release_trust",
        &json!(fingerprint),
        json!({"enabled": true}),
        &Value::Null,
    )?;
    let tmp = TempDir::new(None)?;
    let (msg, sig) = (tmp.0.join("msg"), tmp.0.join("sig"));
    std::fs::write(&msg, canon(manifest)?).map_err(|e| os_err(&e))?;
    openssl(&[
        "pkeyutl".into(),
        "-sign".into(),
        "-rawin".into(),
        "-inkey".into(),
        path_text(&key),
        "-in".into(),
        path_text(&msg),
        "-out".into(),
        path_text(&sig),
    ])?;
    let signature = c.blob(&read_bytes(&sig)?)?;
    Ok(json!({"signer": fingerprint, "signature": signature}))
}

/// `authenticate(c, r)`: a trusted signer, intact evidence and a valid signature. Returns the
/// artifact's path.
pub fn authenticate(c: &mut Store, r: &Value) -> Result<PathBuf, Error> {
    let m = item(r, "manifest")?;
    let trust = c.need_value("release_trust", item(r, "signer")?)?;
    require(
        truthy(item(&trust, "enabled")?) && same(&json!(hashed(m)?), item(r, "id")?),
        "untrusted_release",
        "",
    )?;
    let mut refs = vec![
        item(r, "signer")?.clone(),
        item(r, "signature")?.clone(),
        item(m, "artifact")?.clone(),
    ];
    refs.extend(list(item(m, "evidence")?)?);
    for reference in &refs {
        read_ref(c, reference)?;
    }
    let tmp = TempDir::new(None)?;
    let msg = tmp.0.join("msg");
    std::fs::write(&msg, canon(m)?).map_err(|e| os_err(&e))?;
    let root = c.home.join("artifacts");
    openssl(&[
        "pkeyutl".into(),
        "-verify".into(),
        "-rawin".into(),
        "-pubin".into(),
        "-inkey".into(),
        path_text(&root.join(text(item(r, "signer")?)?)),
        "-in".into(),
        path_text(&msg),
        "-sigfile".into(),
        path_text(&root.join(text(item(r, "signature")?)?)),
    ])?;
    Ok(c.home.join("artifacts").join(text(item(m, "artifact")?)?))
}

/// The receiver's answer as `urllib` reports it.
enum Reply {
    Ok {
        signature: Option<String>,
        body: Vec<u8>,
    },
    Status(u16),
    /// `NoRedirect` raised `REDIRECT_DENIED`.
    Redirect,
    /// OSError or ValueError while sending or reading.
    Failed,
}

/// One request as `urllib.request.build_opener(ops.NoRedirect, ProxyHandler({})).open(req,
/// timeout=10)` sends it, reading at most 100000 bytes of the body.
fn send(method: &str, url: &str, headers: &[(&str, String)], data: Option<&[u8]>) -> Reply {
    let mut roots = Vec::new();
    for cert in rustls_native_certs::load_native_certs().certs {
        roots.push(ureq::tls::Certificate::from_der(cert.as_ref()).to_owned());
    }
    let tls = ureq::tls::TlsConfig::builder()
        .root_certs(ureq::tls::RootCerts::Specific(std::sync::Arc::new(roots)))
        .build();
    let ten = Some(Duration::from_secs(10));
    let agent: ureq::Agent = ureq::Agent::config_builder()
        .tls_config(tls)
        .proxy(None)
        .max_redirects(0)
        .max_redirects_will_error(false)
        .http_status_as_error(false)
        .user_agent("Python-urllib/3.14")
        .accept("")
        .accept_encoding("identity")
        .timeout_resolve(ten)
        .timeout_connect(ten)
        .timeout_send_request(ten)
        .timeout_recv_response(ten)
        .timeout_recv_body(ten)
        .build()
        .into();
    let mut values = Vec::new();
    for (name, value) in headers {
        // http.client encodes header values as Latin-1 and refuses control characters.
        match ureq::http::HeaderValue::from_str(value) {
            Ok(v) => values.push((*name, v)),
            Err(_) => return Reply::Failed,
        }
    }
    let sent = if method == "PUT" {
        let mut request = agent.put(url);
        for (name, value) in &values {
            request = request.header(*name, value.clone());
        }
        request
            .header("Connection", "close")
            .send(data.unwrap_or_default())
    } else {
        let mut request = agent.get(url);
        for (name, value) in &values {
            request = request.header(*name, value.clone());
        }
        request.header("Connection", "close").call()
    };
    let Ok(mut response) = sent else {
        return Reply::Failed;
    };
    let status = response.status().as_u16();
    let latin1 = |v: &ureq::http::HeaderValue| -> String {
        v.as_bytes().iter().map(|&b| char::from(b)).collect()
    };
    if !(200..300).contains(&status) {
        if matches!(status, 301 | 302 | 303 | 307 | 308) {
            let headers = response.headers();
            let location = headers
                .get("location")
                .or_else(|| headers.get("uri"))
                .map(latin1);
            if let Some(location) = location {
                match super::ops::redirect_allowed(&location) {
                    Ok(true) => return Reply::Redirect,
                    Ok(false) => {}
                    Err(_) => return Reply::Failed,
                }
            }
        }
        return Reply::Status(status);
    }
    let signature = response.headers().get("x-signature").map(latin1);
    let mut body = Vec::new();
    let read = response
        .body_mut()
        .with_config()
        .limit(u64::MAX)
        .reader()
        .take(100_000)
        .read_to_end(&mut body);
    match read {
        Ok(_) => Reply::Ok { signature, body },
        Err(_) => Reply::Failed,
    }
}

fn hmac_hex(key: &str, message: &str) -> String {
    super::signals::hmac_sha256(key.as_bytes(), message.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

/// Python's `type(x)` for a JSON value.
fn kind(v: &Value) -> u8 {
    match v {
        Value::Null => 0,
        Value::Bool(_) => 1,
        Value::Number(n) if n.is_f64() => 3,
        Value::Number(_) => 2,
        Value::String(_) => 4,
        Value::Array(_) => 5,
        Value::Object(_) => 6,
    }
}

/// `before_write`: called once, just before the first write to the receiver.
pub type BeforeWrite<'a> = Option<&'a mut dyn FnMut()>;

/// `remote(c, r, target, send=False, recovery=None, promotion=None, before_write=None)`: one
/// signed exchange with a registered remote target, proven by an independent GET.
pub fn remote(
    c: &mut Store,
    r: &Value,
    target: &Value,
    send_it: bool,
    recovery: &Value,
    promotion: &Value,
    mut before_write: BeforeWrite,
) -> Result<Value, Error> {
    let reference = item(target, "credential")?.clone();
    let origin = crate::pylib::text::rstrip_chars(text(item(target, "origin")?)?, "/").to_string();
    let grant = c.need_value("grant", &reference)?;
    require(
        same(&json!(origin), get(&grant, "url")?),
        "unapproved_target",
        "",
    )?;
    let token = super::ops::secret(
        c,
        &reference,
        &json!("deploy"),
        item(r, "project")?,
        &Value::Null,
        false,
    )?;
    let spec = get(item(r, "manifest")?, "rollout")?.clone();
    let canary = truthy(&spec)
        && one_of(item(r, "state")?, &["installing", "canary", "paused"])
        && !(truthy(recovery) || truthy(promotion));
    let effect_of = if truthy(recovery) {
        recovery
    } else if truthy(promotion) {
        promotion
    } else {
        r
    };
    let effect = text(item(effect_of, "id")?)?.to_string();
    let endpoint = if truthy(recovery) {
        "rollbacks"
    } else if truthy(promotion) {
        "promotions"
    } else if canary {
        "canaries"
    } else {
        "releases"
    };
    let path = format!("/{endpoint}/{effect}");
    // Every request of this exchange has the same URL and headers. Hand a URL or header the two
    // HTTP clients could read differently to Python before the first request.
    if !super::ops::simple_url(&format!("{origin}{path}")) || !effect.is_ascii() {
        return Err(Error::new(
            FALLBACK,
            "remote URL outside the exact HTTP range",
        ));
    }
    let progressive = truthy(&spec) || get(target, "progressive")? == &json!(true);
    let mut wrote = false;
    let request = |method: &str, data: &[u8], wrote: bool| -> Result<Option<Value>, Error> {
        let mac = hmac_hex(&token, &format!("{method}\n{path}\n{}", sha256_hex(data)));
        let headers = [
            ("X-Signature", mac),
            ("Idempotency-Key", effect.clone()),
            ("Content-Type", "application/json".to_string()),
        ];
        let url = format!("{origin}{path}");
        let body = if data.is_empty() { None } else { Some(data) };
        match send(method, &url, &headers, body) {
            Reply::Ok { signature, body } => {
                if method == "PUT" && body.is_empty() {
                    return Ok(None);
                }
                if progressive {
                    let expected =
                        hmac_hex(&token, &format!("RECEIPT\n{path}\n{}", sha256_hex(&body)));
                    let given = signature.unwrap_or_default();
                    // hmac.compare_digest refuses non-ASCII text with TypeError.
                    if !given.is_ascii() {
                        return Err(Error::raised("TypeError"));
                    }
                    require(given == expected, "deployment_uncertain", "")?;
                }
                let data = match py::json::loads(&body) {
                    Ok(v) => v,
                    Err(py::json::Loads::Invalid(_)) => {
                        return Err(Error::new("deployment_uncertain", ""));
                    }
                    // Python reads this; Rust cannot hold it exactly. Before any write, Python
                    // serves the request; after one, it can only be an uncertain receipt here.
                    Err(py::json::Loads::Unrepresentable) if !wrote => {
                        return Err(Error::new(FALLBACK, "receipt outside Rust's range"));
                    }
                    Err(py::json::Loads::Unrepresentable) => {
                        return Err(Error::new("deployment_uncertain", ""));
                    }
                };
                require(data.is_object(), "deployment_uncertain", "")?;
                Ok(Some(data))
            }
            Reply::Status(404) if method == "GET" => Ok(None),
            Reply::Status(code) => Err(Error::new("deployment_uncertain", code.to_string())),
            Reply::Redirect => Err(Error::new("REDIRECT_DENIED", "")),
            Reply::Failed => Err(Error::new("deployment_uncertain", "")),
        }
    };
    let mut receipt = request("GET", b"", wrote)?;
    if truthy(promotion) {
        let payload = item(promotion, "payload")?;
        if send_it && receipt.is_none() {
            require(
                py::lt(&json!(now()), item(payload, "expires")?)?,
                "stale_release",
                "",
            )?;
            let Some(callback) = before_write.as_mut() else {
                return Err(Error::new("promotion_pending", ""));
            };
            callback();
            wrote = true;
            request("PUT", canon(payload)?.as_bytes(), wrote)?;
            receipt = request("GET", b"", wrote)?;
        }
        let expected = with(payload, json!({"effect": effect, "applied": true}));
        let ok = match &receipt {
            Some(Value::Object(got)) => {
                let want = dict(&expected)?;
                got.len() == want.len()
                    && want.keys().all(|k| got.contains_key(k))
                    && want
                        .iter()
                        .all(|(k, v)| kind(&got[k]) == kind(v) && same(&got[k], v))
            }
            _ => false,
        };
        require(ok, "deployment_uncertain", "")?;
        return Ok(receipt.expect("receipt"));
    }
    if !recovery.is_null() {
        let payload = item(recovery, "payload")?;
        if send_it && receipt.is_none() {
            let Some(callback) = before_write.as_mut() else {
                return Err(Error::new("rollback_uncertain", ""));
            };
            callback();
            wrote = true;
            request("PUT", canon(payload)?.as_bytes(), wrote)?;
            receipt = request("GET", b"", wrote)?;
        }
        let ok = match &receipt {
            Some(got @ Value::Object(m)) if !m.is_empty() => {
                m.contains_key("active")
                    && m.contains_key("artifact")
                    && same(get(got, "expected")?, item(r, "id")?)
                    && same(get(got, "active")?, item(payload, "restore")?)
                    && same(get(got, "artifact")?, item(payload, "artifact")?)
                    && get(got, "applied")? == &json!(true)
            }
            _ => false,
        };
        require(ok, "rollback_uncertain", "")?;
        let got = receipt.expect("receipt");
        let mut out = Map::new();
        for k in ["expected", "active", "artifact", "applied"] {
            out.insert(k.into(), item(&got, k)?.clone());
        }
        return Ok(Value::Object(out));
    }
    let manifest = item(r, "manifest")?.clone();
    if send_it && receipt.is_none() {
        let signature = read_ref(c, item(r, "signature")?)?;
        let artifact = read_ref(c, item(&manifest, "artifact")?)?;
        let mut envelope = json!({
            "manifest": manifest, "signer": item(r, "signer")?,
            "signature": super::replay_bundle::b64encode(&signature),
            "artifact": super::replay_bundle::b64encode(&artifact),
        });
        if canary {
            let until = item(r, "canary_until")?;
            require(py::lt(&json!(now()), until)?, "stale_release", "")?;
            envelope["expires"] = until.clone();
        }
        wrote = true;
        request("PUT", canon(&envelope)?.as_bytes(), wrote)?;
        receipt = request("GET", b"", wrote)?;
    }
    let ok = match &receipt {
        Some(got @ Value::Object(m)) if !m.is_empty() => {
            same(get(got, "release")?, item(r, "id")?)
                && same(get(got, "artifact")?, item(&manifest, "artifact")?)
                && get(got, "healthy")?.is_boolean()
        }
        _ => false,
    };
    require(ok, "deployment_uncertain", "")?;
    let got = receipt.expect("receipt");
    let mut result = json!({
        "release": item(&got, "release")?, "artifact": item(&got, "artifact")?,
        "healthy": item(&got, "healthy")?,
    });
    if canary {
        let expected = [
            ("expires", item(r, "canary_until")?.clone()),
            ("previous", item(&manifest, "previous")?.clone()),
            ("exposure", item(&spec, "first_exposure_percent")?.clone()),
        ];
        for (k, v) in &expected {
            let found = get(&got, k)?;
            if kind(found) != kind(v) {
                return Err(Error::new("deployment_uncertain", ""));
            }
            require(same(item(&got, k)?, v), "deployment_uncertain", "")?;
        }
        for (k, v) in expected {
            result[k] = v;
        }
    } else if truthy(&spec) {
        let exposure = get(&got, "exposure")?;
        require(
            kind(exposure) == 2 && same(exposure, &json!(100)),
            "deployment_uncertain",
            "",
        )?;
    }
    if !canary && !truthy(item(&result, "healthy")?) {
        // Act on an explicit negative only after authenticating this exact target and exposure.
        let observed = get(target, "progressive")? == &json!(true)
            && one_of(item(r, "state")?, &["active", "retired"]);
        return Err(Error::new(
            if observed {
                "target_unhealthy"
            } else {
                "deployment_uncertain"
            },
            "",
        ));
    }
    let _ = wrote;
    Ok(result)
}

/// `production(c, r, install=False)`: install (when asked) and read back the serving target.
pub fn production(c: &mut Store, r: &Value, install: bool) -> Result<Value, Error> {
    let p = c.need_value("project", item(r, "project")?)?;
    let policy = item(&p, "policy")?.clone();
    let artifact = authenticate(c, r)?;
    let m = item(r, "manifest")?;
    let current = same(&json!(hashed(&policy)?), item(m, "policy")?)
        || (one_of(item(r, "state")?, &["active", "retired"])
            && rollout::compatible(&policy, get(m, "serving_policy")?)?);
    require(current, "policy_changed", "")?;
    if has(&policy, "remote_target")? {
        require(
            !truthy(get(r, "canary")?) || truthy(get(m, "rollout")?),
            "unsupported_remote_canary",
            "",
        )?;
        let target = item(&policy, "remote_target")?.clone();
        return remote(c, r, &target, install, &Value::Null, &Value::Null, None);
    }
    let digest_of = item(m, "artifact")?.clone();
    if !truthy(get(&policy, "product")?) {
        let root = c
            .home
            .join("targets")
            .join(safe(item(&p, "id")?)?)
            .join(text(item(r, "id")?)?);
        if install && !exists(&root.join("application.tar")) {
            std::fs::create_dir_all(&root).map_err(|e| os_err(&e))?;
            let tmp = TempDir::new(Some(&root))?;
            let staged = tmp.0.join("application.tar");
            std::fs::copy(&artifact, &staged).map_err(|e| os_err(&e))?;
            require(
                same(&json!(sha256_hex(&read_bytes(&staged)?)), &digest_of),
                "target_mismatch",
                "",
            )?;
            std::fs::rename(&staged, root.join("application.tar")).map_err(|e| os_err(&e))?;
        }
        let installed = root.join("application.tar");
        let ok = is_file(&installed)
            && !is_symlink(&installed)
            && same(&json!(sha256_hex(&read_bytes(&installed)?)), &digest_of);
        require(ok, "target_mismatch", "")?;
        return Ok(json!({"path": path_text(&root), "artifact": digest_of}));
    }
    let name = text(item(r, "container")?)?.to_string();
    if install && !checks::container_exists(&name, None)? {
        checks::launch(
            &artifact,
            &policy,
            &json!(["python3", "server.py"]),
            &json!("app"),
            checks::Launch {
                persistent: true,
                name: Some(name.clone()),
                runtime_id: text(item(r, "id")?)?.to_string(),
                ..checks::Launch::default()
            },
        )?;
    }
    let script = item(m, "script")?;
    require(script.is_string(), "serving_version", "")?;
    let instance = checks::readback(
        &name,
        item(r, "id")?,
        Some(text(&digest_of)?),
        script.as_str(),
    )?;
    Ok(json!({"container": name, "instance": instance, "artifact": digest_of}))
}

/// `readback(c, r)`: observe the active target without advancing the release or deployment.
fn readback(c: &mut Store, r: &Value) -> Result<Value, Error> {
    require(c.role == c.actor && c.actor == "owner", "denied", "")?;
    require(!is(item(r, "state")?, "withdrawing"), "pending_release", "")?;
    let d = get_record(c, "deployment", item(r, "project")?)?;
    if !is(item(r, "state")?, "active")
        || !same(get(&d, "active")?, item(r, "id")?)
        || truthy(get(&d, "pending")?)
    {
        return production(c, r, false);
    }
    let p = c.need_value("project", item(r, "project")?)?;
    let scope = super::readiness_operations::readback_scope(c, &p, &d, r)?;
    let outcome = production(c, r, false).and_then(|receipt| {
        require(same(&receipt, get(r, "receipt")?), "target_mismatch", "")?;
        Ok(receipt)
    });
    let receipt = match outcome {
        Ok(receipt) => receipt,
        Err(e) if e.code == FALLBACK => return Err(e),
        Err(e) => {
            // Keep the failure even when the RPC rolls back. It supersedes a recent success.
            put(
                c,
                "release_readback",
                item(r, "id")?,
                json!({"project": item(&p, "id")?, "scope": scope, "verified": false}),
                &Value::Null,
            )?;
            c.checkpoint()?;
            return Err(e);
        }
    };
    // A historic artifact can still be intact after a project or authority change.
    // Such a check returns its receipt but cannot refresh current delivery evidence.
    let basis = super::readiness_operations::delivery(c, &p, false)?;
    if one_of(
        item(&basis, "reason")?,
        &["delivery_observed", "delivery_stale"],
    ) {
        put(
            c,
            "release_readback",
            item(r, "id")?,
            json!({"project": item(&p, "id")?, "scope": scope, "verified": true}),
            &Value::Null,
        )?;
    }
    Ok(receipt)
}

/// `activate(c, r)`: make a fully observed release the active one.
pub fn activate(c: &mut Store, r: &Value) -> Result<Value, Error> {
    require(
        rollout::complete(c, r)? && !truthy(get(r, "restoring")?),
        "post_deploy_pending",
        "",
    )?;
    let d = c.need_value("deployment", item(r, "project")?)?;
    let m = item(r, "manifest")?.clone();
    require(
        same(get(&d, "pending")?, item(r, "id")?)
            && same(get(&d, "active")?, item(&m, "previous")?),
        "stale_activation",
        "",
    )?;
    if truthy(get(&d, "active")?) {
        let prior = c.need_value("release", item(&d, "active")?)?;
        if truthy(get(&m, "rollout")?) {
            let project = c.need_value("project", item(r, "project")?)?;
            if !has(item(&project, "policy")?, "remote_target")? {
                rollout::check_predecessor(c, r)?;
            }
        }
        put(
            c,
            "release",
            item(&prior, "id")?,
            with(&prior, json!({"state": "retired"})),
            &Value::Null,
        )?;
    }
    put(
        c,
        "deployment",
        item(r, "project")?,
        with(&d, json!({"active": item(r, "id")?, "pending": null})),
        &Value::Null,
    )?;
    let reconciliation = item(&m, "reconciliation")?.clone();
    for (key, binding) in dict(&get_or(&m, "conformance", json!({}))?)? {
        let prd = c.need("prd", key)?;
        require(
            same(&json!(hashed(&prd)?), item(binding, "digest")?)
                && !truthy(item(binding, "pending")?),
            "stale_prd",
            "",
        )?;
    }
    super::delivery_review::close(c, r)?;
    for cid in py::iterate(item(&reconciliation, "companions")?)? {
        let candidate = c.need_value("candidate", &cid)?;
        let ticket = c.need_value("ticket", item(&candidate, "ticket")?)?;
        if is(item(&ticket, "state")?, "integrated") {
            work_transition(
                c,
                &ticket,
                "completed",
                "combined release",
                &json!({"release": item(r, "id")?}),
            )?;
        }
    }
    for tid in list(item(&reconciliation, "cancelled")?)? {
        let ticket = c.need_value("ticket", &tid)?;
        if is(item(&ticket, "state")?, "integrated") {
            work_transition(
                c,
                &ticket,
                "superseded",
                "reverted before delivery",
                &json!({}),
            )?;
        }
    }
    put(
        c,
        "release",
        item(r, "id")?,
        with(r, json!({"state": "active", "exposure": 100, "flag": null})),
        &Value::Null,
    )
}

/// `review_remote(c, project, proof)`: every remote verdict still stands.
pub fn review_remote(c: &mut Store, project: &Value, proof: &Value) -> Result<(), Error> {
    for check in list(item(item(proof, "plan")?, "remote")?)? {
        let verdict = transport_attest(c, project, &check, item(proof, "manifest")?, true)?;
        let mut stands = false;
        if is(item(&verdict, "state")?, "passed") {
            for old in list(item(proof, "tests")?)? {
                if same(get(&old, "effect")?, item(&verdict, "effect")?)
                    && is(item(&old, "state")?, "passed")
                {
                    stands = true;
                    break;
                }
            }
        }
        require(stands, "remote_verdict_changed", "")?;
    }
    Ok(())
}

fn promote(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let cid = item(a, "candidate")?.clone();
    let mut existing = None;
    for r in c.all("release")? {
        if same(item(item(&r, "manifest")?, "candidate")?, &cid) {
            existing = Some(r);
            break;
        }
    }
    if let Some(e) = &existing {
        require(!truthy(get(e, "restoring")?), "pending_release", "")?;
        if !is(item(e, "state")?, "installing") {
            if one_of(item(e, "state")?, &["active", "canary", "paused"]) {
                let receipt = production(c, e, false)?;
                require(same(&receipt, item(e, "receipt")?), "target_mismatch", "")?;
            }
            return Ok(e.clone());
        }
    }
    let cand = c.need_value("candidate", &cid)?;
    let (t, p, _, _, _, key) = preflight(c, &cand, false)?;
    let proof = report(c, &cid, &key, true)?;
    require(!truthy(get(&proof, "pending_prd")?), "incomplete_prd", "")?;
    let verified = get_record(c, "verified", item(&p, "id")?)?;
    let current = same(get(&verified, "candidate")?, &cid)
        && same(&heads(&p)?, item(&cand, "pins")?)
        && same(item(&verified, "verification")?, item(&proof, "run")?)
        && same(
            get(&c.need_value("pr", &cid)?, "verified_run")?,
            item(&proof, "run")?,
        );
    require(current, "stale_candidate", "")?;
    let review = code_review_gate(c, &p, &cand)?;
    require(
        same(
            get(&c.need_value("pr", &cid)?, "code_review")?,
            get(&review, "code_review")?,
        ),
        "review_changed",
        "",
    )?;
    let d = c
        .get_value("deployment", item(&p, "id")?)?
        .unwrap_or_else(|| json!({"sequence": 0}));
    review_remote(c, &p, &proof)?;
    let archive = get(
        item(item(&proof, "manifest")?, "reconciliation")?,
        "archive",
    )?
    .clone();
    if truthy(&archive) {
        delivery_baseline_confirm_heads(c, &archive)?;
    }
    let (r, rid) = match &existing {
        None => {
            require(!truthy(get(&d, "pending")?), "pending_canary", "")?;
            if truthy(get(&d, "active")?) {
                let active = c.need_value("release", item(&d, "active")?)?;
                require(!truthy(get(&active, "restoring")?), "pending_release", "")?;
            }
            let mut manifest = with(
                item(&proof, "manifest")?,
                json!({
                    "evidence": item(&proof, "evidence")?, "verifier": item(&proof, "verifier")?,
                    "run": item(&proof, "run")?,
                }),
            );
            for (k, v) in dict(&review)? {
                if matches!(k.as_str(), "evidence" | "verifier" | "run") {
                    return Err(Error::raised("TypeError"));
                }
                manifest[k] = v.clone();
            }
            if has(&manifest, "rollout")? {
                // Only a controller aware of this contract can find the acceptance binding.
                // Earlier readers stop at acceptance_reverification_required on a healthy sample.
                let acceptance = manifest
                    .as_object_mut()
                    .and_then(|m| m.shift_remove("acceptance"))
                    .ok_or_else(|| Error::raised("KeyError"))?;
                manifest["rollout"] = with(
                    item(&manifest, "rollout")?,
                    json!({"acceptance": acceptance}),
                );
            }
            let rid = hashed(&manifest)?;
            let product = truthy(get(item(&p, "policy")?, "product")?);
            let container = if product {
                json!(format!("mw-{}", uid()))
            } else {
                Value::Null
            };
            let canary = truthy(get(&t, "canary")?) || truthy(get(&manifest, "rollout")?);
            let signed = sign(c, &manifest)?;
            let mut data = json!({
                "project": item(&p, "id")?, "manifest": manifest, "created": now(),
                "canary": canary, "state": "installing", "stages": ["development"],
                "container": container,
            });
            for (k, v) in dict(&signed)? {
                data[k] = v.clone();
            }
            let r = put(c, "release", &json!(rid), data, &Value::Null)?;
            put(
                c,
                "deployment",
                item(&p, "id")?,
                with(&d, json!({"pending": rid})),
                &Value::Null,
            )?;
            if has(item(&r, "manifest")?, "assurance")? {
                // Record debt with the release, so whichever reader activates it leaves a trace.
                super::assurance::record(c, &r)?;
            }
            c.checkpoint()?;
            (r, rid)
        }
        Some(e) => {
            let rid = record_id(item(e, "id")?)?;
            require(
                same(get(&d, "pending")?, &json!(rid))
                    && same(item(item(e, "manifest")?, "run")?, item(&proof, "run")?),
                "stale_candidate",
                "",
            )?;
            (e.clone(), rid)
        }
    };
    let mut r = r;
    let artifact = authenticate(c, &r)?;
    let stages = item(&r, "stages")?;
    if !py::within(stages, &json!("staging"))? {
        let stage = if truthy(get(&r, "container")?) {
            let history = recipe(c, &cand, &p, &t, false)?.2;
            c.unlock()?;
            let script = text(item(item(&r, "manifest")?, "script")?).map(str::to_string);
            let root = c.root.clone();
            let staged = script.and_then(|script| {
                checks::integrated(&root, &artifact, item(&p, "policy")?, &t, &history, &script)
            });
            c.lock()?;
            staged?
        } else {
            json!({"artifact": sha256_hex(&read_bytes(&artifact)?)})
        };
        let rev = item(&r, "rev")?.clone();
        r = put(
            c,
            "release",
            &json!(rid),
            with(
                &r,
                json!({"stages": ["development", "staging"], "staging": stage}),
            ),
            &rev,
        )?;
        c.checkpoint()?;
    }
    let fresh = same(&preflight(c, &cand, false)?.5, &key)
        && same(&heads(&p)?, item(&cand, "pins")?)
        && same(
            get(&c.need_value("deployment", item(&p, "id")?)?, "pending")?,
            &json!(rid),
        )
        && same(item(&c.need("release", &rid)?, "rev")?, item(&r, "rev")?);
    require(fresh, "stale_candidate", "")?;
    delivery_readiness_confirm_staging(&proof, item(&r, "staging")?)?;
    if truthy(get(&r, "container")?) {
        review_remote(c, &p, &proof)?;
    }
    let exposure = get(item(&r, "manifest")?, "rollout")?.clone();
    if truthy(&exposure) {
        if let Err(exc) = rollout::before_install(c, &r) {
            if !py::is_error(&exc) {
                return Err(exc);
            }
            let unsent = existing.is_none()
                && exc.code == "deployment_uncertain"
                && has(item(&p, "policy")?, "remote_target")?
                && !has(&r, "canary_until")?
                && same(item(&c.need("release", &rid)?, "rev")?, item(&r, "rev")?);
            if unsent {
                // Only this initial writer knows the receiver was never asked to install.
                // A failed withdrawal may have changed both releases during before_install.
                let marker = delivery_recovery_unsent(c, &p, &r, &cand, true)?;
                // work.finish commits the refusal together with the suspended attempt.
                let rev = item(&r, "rev")?.clone();
                put(
                    c,
                    "release",
                    &json!(rid),
                    with(&r, json!({"install_refusal": marker})),
                    &rev,
                )?;
                return Err(Error::new("predecessor_unconfirmed", ""));
            }
            return Err(exc);
        }
        if !has(&r, "canary_until")? {
            let rev = item(&r, "rev")?.clone();
            let base = without(&r, &["install_refusal"]);
            let until = py::add(&json!(now()), item(&exposure, "ttl_seconds")?)?;
            r = put(
                c,
                "release",
                &json!(rid),
                with(&base, json!({"canary_until": until})),
                &rev,
            )?;
            c.checkpoint()?;
            let fresh = same(&preflight(c, &cand, false)?.5, &key)
                && same(item(&c.need("release", &rid)?, "rev")?, item(&r, "rev")?);
            require(fresh, "stale_candidate", "")?;
        }
        rollout::check_observer(c, &p)?;
    }
    let receipt = production(c, &r, true)?;
    installed(c, &p, &t, &d, &r, &receipt)
}

/// `installed(c, p, t, d, r, receipt)`: record the production-equivalent stage.
fn installed(
    c: &mut Store,
    p: &Value,
    t: &Value,
    d: &Value,
    r: &Value,
    receipt: &Value,
) -> Result<Value, Error> {
    let rid = item(r, "id")?.clone();
    let mut stages = list(item(r, "stages")?)?;
    stages.push(json!("production-equivalent"));
    let mut r = with(r, json!({"receipt": receipt, "stages": stages}));
    let sequence = py::add(item(d, "sequence")?, &json!(1))?;
    put(
        c,
        "deployment",
        item(p, "id")?,
        with(d, json!({"pending": rid, "sequence": sequence})),
        &Value::Null,
    )?;
    if truthy(item(&r, "canary")?) {
        let ttl = get_or(item(p, "policy")?, "canary_seconds", json!(86400))?;
        let rollout_spec = get_or(item(&r, "manifest")?, "rollout", json!({}))?;
        let limit = get_or(&rollout_spec, "first_exposure_percent", json!(5))?;
        let fallback = py::add(&json!(now()), &ttl)?;
        let expires = get_or(&r, "canary_until", fallback)?;
        r = with(
            &r,
            json!({
                "state": "canary", "exposure": limit, "exposed_at": now(),
                "flag": {"owner": item(t, "id")?, "expires": expires, "goal": item(t, "acceptance")?},
            }),
        );
        if has(item(&r, "manifest")?, "rollout")? && get(receipt, "healthy")? == &json!(false) {
            let saved = put(c, "release", &rid, r, &Value::Null)?;
            rollback(c, &saved, "unhealthy target", false)?;
            return Err(Error::new("target_unhealthy", ""));
        }
        let experiment = get(t, "experiment")?;
        if truthy(experiment)
            && c.get_value("experiment", experiment)?
                .is_some_and(|v| truthy(&v))
        {
            return economy_learn_bind_canary(c, &r, t);
        }
        return put(c, "release", &rid, r, &Value::Null);
    }
    activate(c, &r)
}

fn reconcile_delivery(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let r = c.need_value("release", item(a, "release")?)?;
    require(
        c.role == c.actor
            && c.actor == "owner"
            && (!truthy(item(&r, "canary")?) || truthy(get(item(&r, "manifest")?, "rollout")?)),
        "denied",
        "",
    )?;
    require(
        !is(item(&r, "state")?, "withdrawing"),
        "pending_release",
        "",
    )?;
    require(
        !truthy(get(&r, "install_refusal")?),
        "installation_uncertain",
        "",
    )?;
    if is(item(&r, "state")?, "active") {
        let receipt = production(c, &r, false)?;
        require(same(&receipt, item(&r, "receipt")?), "target_mismatch", "")?;
        return Ok(r);
    }
    let m = item(&r, "manifest")?.clone();
    let d = c.need_value("deployment", item(&r, "project")?)?;
    let t = c.need_value("ticket", item(&m, "ticket")?)?;
    let cand = c.need_value("candidate", item(&m, "candidate")?)?;
    let p = c.need_value("project", item(&r, "project")?)?;
    let state = item(&r, "state")?.clone();
    if truthy(get(&r, "activating")?) && one_of(&state, &["canary", "paused"]) {
        let active = rollout::activate_remote(c, &r, &Value::Null, true)?;
        if is(item(&active, "state")?, "active") {
            work_transition(
                c,
                &t,
                "completed",
                "promotion reconciled",
                &json!({"release": item(&r, "id")?}),
            )?;
        }
        return Ok(active);
    }
    if one_of(&state, &["canary", "paused"]) && !truthy(get(&r, "restoring")?) {
        rollout::current(c, &r, false)?;
        return Ok(r);
    }
    let mut ok = is(&state, "installing")
        && py::within(item(&r, "stages")?, &json!("staging"))?
        && same(get(&d, "pending")?, item(&r, "id")?)
        && same(item(&d, "sequence")?, item(&m, "deployment")?)
        && is(item(&t, "state")?, "suspended")
        && is(get(&t, "cause")?, "deployment_uncertain")
        && same(get(&t, "last_attempt")?, item(&cand, "attempt")?);
    if ok {
        ok = !work_blockers(c, &t, false)?
            && same(&heads(&p)?, item(&cand, "pins")?)
            && same(
                item(&c.need_value("verified", item(&p, "id")?)?, "verification")?,
                item(&m, "run")?,
            );
    }
    require(ok, "stale_candidate", "")?;
    let slot = c.need_value("attempt", item(&cand, "attempt")?)?;
    require(
        same(item(&slot, "project_revision")?, item(&p, "rev")?)
            && same(item(&slot, "version")?, &get_or(&t, "version", json!(0))?),
        "stale_policy",
        "",
    )?;
    require(
        same(&super::knowledge::pins(c, &t, None)?, item(&m, "intent")?),
        "stale_intent",
        "",
    )?;
    let (spec, manifest, history) = recipe(c, &cand, &p, &t, false)?;
    let key = json!(hashed(&json!([
        super::assurance::keyed(&spec)?,
        manifest,
        history,
        get(&t, "design")?,
        get(&t, "scenario")?,
        get(&t, "dependencies")?,
    ]))?);
    let proof = report(c, item(&cand, "id")?, &key, true)?;
    require(
        same(item(&proof, "run")?, item(&m, "run")?),
        "proof_required",
        "",
    )?;
    review_remote(c, &p, &proof)?;
    require(
        same(
            get(&code_review_gate(c, &p, &cand)?, "code_review")?,
            get(&m, "code_review")?,
        ),
        "review_changed",
        "",
    )?;
    if has(&m, "rollout")? {
        rollout::before_install(c, &r)?;
        require(has(&r, "canary_until")?, "installation_uncertain", "")?;
    }
    let receipt = production(c, &r, false)?;
    let result = installed(c, &p, &t, &d, &r, &receipt)?;
    let canary = truthy(item(&r, "canary")?);
    work_transition(
        c,
        &t,
        if canary { "observing" } else { "completed" },
        "delivery reconciled",
        &json!({"release": item(&r, "id")?}),
    )?;
    if canary && !py::lt(&json!(now()), item(item(&result, "flag")?, "expires")?)? {
        return rollback(c, &result, "expired canary", false);
    }
    Ok(result)
}

/// `cancel_stale_install(c, r, reason)`: release a local reservation. No remote calls, target
/// edits or change of landing authority.
fn cancel_stale_install(c: &mut Store, r: &Value, reason: &str) -> Result<Value, Error> {
    require(c.actor == c.role && c.role == "owner", "denied", "")?;
    if is(item(r, "state")?, "withdrawn") && get(r, "cancelled_before_install")? == &json!(true) {
        return Ok(r.clone());
    }
    let m = item(r, "manifest")?.clone();
    let p = c.need_value("project", item(r, "project")?)?;
    let d = c.need_value("deployment", item(&p, "id")?)?;
    let policy = item(&p, "policy")?;
    let stages = item(r, "stages")?;
    let ok = is(item(r, "state")?, "installing")
        && !has(r, "receipt")?
        && !truthy(get(r, "container")?)
        && (same(stages, &json!(["development"]))
            || same(stages, &json!(["development", "staging"])))
        && same(get(&d, "pending")?, item(r, "id")?)
        && same(get(&d, "active")?, item(&m, "previous")?)
        && same(item(&d, "sequence")?, item(&m, "deployment")?)
        && same(&json!(hashed(policy)?), item(&m, "policy")?)
        && !has(policy, "remote_target")?
        && !truthy(get(policy, "product")?);
    require(ok, "installation_uncertain", "")?;
    let t = c.need_value("ticket", item(&m, "ticket")?)?;
    let cand = c.need_value("candidate", item(&m, "candidate")?)?;
    let slot = c.need_value("attempt", item(&cand, "attempt")?)?;
    let mut ok = same(item(&cand, "ticket")?, item(&t, "id")?)
        && same(item(&t, "project")?, item(&p, "id")?)
        && same(get(&t, "candidate")?, item(&cand, "id")?)
        && same(item(&slot, "ticket")?, item(&t, "id")?)
        && !truthy(get(&t, "attempt")?)
        && same(get(&t, "last_attempt")?, item(&slot, "id")?)
        && same(item(&t, "state")?, item(&slot, "state")?)
        && is(item(&slot, "state")?, "suspended")
        && same(get(&t, "cause")?, get(&slot, "reason")?)
        && is(get(&slot, "reason")?, "stale_intent")
        && same(item(&slot, "intent")?, item(&m, "intent")?);
    if ok {
        ok = !same(&super::knowledge::pins(c, &t, None)?, item(&m, "intent")?);
    }
    require(ok, "installation_uncertain", "")?;
    authenticate(c, r)?;
    // Even a partial directory is evidence of possible installation. Only absence is conclusive.
    let target = c
        .home
        .join("targets")
        .join(safe(item(&p, "id")?)?)
        .join(text(item(r, "id")?)?);
    match std::fs::symlink_metadata(&target) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
        _ => return Err(Error::new("installation_uncertain", "")),
    }
    let previous = item(&m, "previous")?;
    if truthy(previous) {
        let prior = c.need_value("release", previous)?;
        let mut ok =
            is(item(&prior, "state")?, "active") && same(item(&prior, "project")?, item(&p, "id")?);
        if ok {
            ok = same(&production(c, &prior, false)?, item(&prior, "receipt")?);
        }
        require(ok, "target_mismatch", "")?;
    }
    put(
        c,
        "deployment",
        item(&p, "id")?,
        with(&d, json!({"pending": null})),
        item(&d, "rev")?,
    )?;
    put(
        c,
        "release",
        item(r, "id")?,
        with(
            r,
            json!({"state": "withdrawn", "exposure": 0, "cancelled_before_install": true, "reason": reason}),
        ),
        item(r, "rev")?,
    )
}

/// `rollback(c, r, reason, regression=False)`.
pub fn rollback(c: &mut Store, r: &Value, reason: &str, regression: bool) -> Result<Value, Error> {
    if is(item(r, "state")?, "installing") || truthy(get(r, "cancelled_before_install")?) {
        return cancel_stale_install(c, r, reason);
    }
    let d = c.need_value("deployment", item(r, "project")?)?;
    if is(item(r, "state")?, "withdrawing") {
        return delivery_recovery_resume(c, &d, r);
    }
    if regression && same(item(r, "id")?, get(&d, "active")?) && truthy(get(&d, "pending")?) {
        let pending = c.need_value("release", item(&d, "pending")?)?;
        if truthy(get(item(&pending, "manifest")?, "rollout")?) {
            return delivery_recovery_both(c, &d, r, &pending, reason);
        }
    }
    let serving = {
        let pending = get(&d, "pending")?;
        if truthy(pending) {
            pending.clone()
        } else {
            get(&d, "active")?.clone()
        }
    };
    require(
        one_of(item(r, "state")?, &["active", "paused", "canary"])
            && same(item(r, "id")?, &serving),
        "stale_release",
        "",
    )?;
    let previous = item(item(r, "manifest")?, "previous")?.clone();
    let mut r = r.clone();
    let mut reason = reason.to_string();
    if truthy(get(item(&r, "manifest")?, "rollout")?) {
        r = rollout::begin_restore(c, &r, &reason)?;
        reason = text(item(item(&r, "restoring")?, "reason")?)?.to_string();
        let now_rev = item(&c.need_value("deployment", item(&r, "project")?)?, "rev")?.clone();
        require(same(&now_rev, item(&d, "rev")?), "stale_release", "")?;
    }
    if let Err(exc) = delivery_recovery_restore(c, &d, &r, &previous) {
        if !py::is_error(&exc) {
            return Err(exc);
        }
        let progressive = truthy(get(item(&r, "manifest")?, "rollout")?);
        if exc.code != "target_unhealthy"
            || !progressive
            || !same(get(&d, "pending")?, item(&r, "id")?)
            || !same(get(&d, "active")?, &previous)
        {
            return Err(exc);
        }
        let prior = c.need_value("release", &previous)?;
        delivery_recovery_both(c, &d, &prior, &r, "unhealthy predecessor on readback")?;
        return c.need_value("release", item(&r, "id")?);
    }
    let result = withdrawn(c, &r, &previous, &reason)?;
    c.checkpoint()?;
    let container = get(&r, "container")?;
    let name = if truthy(container) {
        text(container)?
    } else {
        ""
    };
    checks::remove(name, None)?;
    Ok(result)
}

/// `withdrawn(c, r, previous, reason)`: record the incident and suspend affected tickets.
pub fn withdrawn(c: &mut Store, r: &Value, previous: &Value, reason: &str) -> Result<Value, Error> {
    let mut r = rollout::restored(r)?;
    if !truthy(previous) && truthy(get(&r, "restoration")?) {
        match r.get_mut("restoration") {
            Some(Value::Object(restoration)) => {
                restoration.insert("met".into(), json!(false));
                restoration.insert("available".into(), json!(false));
            }
            _ => return Err(Error::raised("AttributeError")),
        }
    }
    let mut announcements = Vec::new();
    for entry in c.all("announcement")? {
        if same(item(&entry, "release")?, item(&r, "id")?) {
            announcements.push(item(&entry, "id")?.clone());
        }
    }
    let mut incident = json!({
        "project": item(&r, "project")?, "ticket": item(item(&r, "manifest")?, "ticket")?,
        "cause": reason, "restored": previous,
    });
    if has(&r, "restoration")? {
        incident["restoration"] = item(&r, "restoration")?.clone();
    }
    incident["announcements"] = json!(announcements);
    put(c, "incident", item(&r, "id")?, incident, &Value::Null)?;
    let result = put(
        c,
        "release",
        item(&r, "id")?,
        with(
            &r,
            json!({"state": "withdrawn", "exposure": 0, "flag": null, "reason": reason}),
        ),
        &Value::Null,
    )?;
    let manifest = item(&r, "manifest")?;
    let mut affected: Vec<Value> = vec![item(manifest, "ticket")?.clone()];
    for change in list(item(manifest, "changes")?)? {
        for tid in list(item(&change, "tickets")?)? {
            py::hashable(&tid)?;
            if !affected.iter().any(|a| same(a, &tid)) {
                affected.push(tid);
            }
        }
    }
    for tid in affected {
        let ticket = c.need_value("ticket", &tid)?;
        if same(get(&ticket, "release")?, item(&r, "id")?)
            && one_of(item(&ticket, "state")?, &["completed", "observing"])
        {
            work_transition(
                c,
                &ticket,
                "suspended",
                &format!("withdrawn: {reason}"),
                &json!({}),
            )?;
        }
    }
    Ok(result)
}

/// `expire_flags(c, progressive_only=False)`: expiration and an interrupted restoration do not
/// depend on worker admission.
pub fn expire_flags(c: &mut Store, progressive_only: bool) -> Result<(), Error> {
    for rid in rollout::watching(c)? {
        let key = py::str(&rid);
        super::faults::aside(c, "release", &key, |c| expire(c, &rid, progressive_only))?;
    }
    Ok(())
}

fn expire(c: &mut Store, rid: &Value, progressive_only: bool) -> Result<(), Error> {
    let release = c.need_value("release", rid)?;
    if progressive_only && !has(item(&release, "manifest")?, "rollout")? {
        return Ok(());
    }
    if !truthy(get(&release, "restoring")?) {
        let live = one_of(item(&release, "state")?, &["paused", "canary"]);
        if !live || py::lt(&json!(now()), item(item(&release, "flag")?, "expires")?)? {
            return Ok(());
        }
    }
    if let Err(exc) = rollback(c, &release, "expired canary", false) {
        if !py::is_error(&exc) {
            return Err(exc);
        }
        c.rollback();
        c.lock()?;
        c.event(
            "recovery.error",
            &record_id(item(&release, "id")?)?,
            &json!({"reason": exc.code}),
        )?;
    }
    Ok(())
}

// ---- Canary observations.

/// `type(x) is int`: an integer, never a bool or float.
fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if !n.is_f64())
}

fn observe(c: &mut Store, a: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    let event_ok = match get(a, "event")? {
        Value::String(e) => {
            let n = py::len(py::strip(e));
            0 < n && n <= 160
        }
        _ => false,
    };
    require(event_ok, "invalid_event", "")?;
    let r = c.need_value("release", item(a, "release")?)?;
    let key = hashed(&json!([item(&r, "id")?, item(a, "event")?]))?;
    let prior = c.get("observation", &key)?;
    if let Some(prior) = prior.filter(truthy) {
        // `prior.get("request_data", prior["sample"])` reads the sample first.
        let sample = item(&prior, "sample")?.clone();
        let recorded = dict(&prior)?.get("request_data").cloned().unwrap_or(sample);
        require(canon(&recorded)? == canon(a)?, "event_conflict", "")?;
        return Ok(r);
    }
    require(
        one_of(item(&r, "state")?, &["paused", "canary", "active"]),
        "stale_release",
        "",
    )?;
    let manifest = item(&r, "manifest")?.clone();
    let t = c.need_value("ticket", item(&manifest, "ticket")?)?;
    let p = c.need_value("project", item(&r, "project")?)?;
    let policy = item(&p, "policy")?.clone();
    let mut minimum = 100;
    let original = a.clone();
    let mut a = a.clone();
    if truthy(item(&p, "managed")?)
        && truthy(get(&policy, "synthetic_waitlist")?)
        && is(get(&t, "scenario")?, "waitlist")
    {
        // Only the local synthetic product can use the two-outcome acceptance
        // cohort. Never credit operator-supplied counts for this experiment.
        let names = keys(&a)?;
        let exact = names.len() == 3
            && ["release", "event", "from_gateway"]
                .iter()
                .all(|k| names.iter().any(|n| n == k))
            && item(&a, "from_gateway")? == &json!(true);
        require(exact, "gateway_observation_required", "")?;
        let mut cohort = Vec::new();
        for v in c.all("pilot_outcome")? {
            if same(item(&v, "release")?, item(&r, "id")?) {
                cohort.push(v);
            }
        }
        let mut decisions: Vec<Value> = Vec::new();
        for v in &cohort {
            let d = item(v, "decision")?;
            py::hashable(d)?;
            if !decisions.iter().any(|x| same(x, d)) {
                decisions.push(d.clone());
            }
        }
        let both = decisions.len() == 2
            && ["accept", "decline"]
                .iter()
                .all(|k| decisions.iter().any(|d| is(d, k)));
        require(both, "missing_outcomes", "")?;
        minimum = 2;
        let mut errors = 0i64;
        let mut healthy = true;
        let mut duplicates = Vec::new();
        let mut latency = Vec::new();
        for v in &cohort {
            if !truthy(item(v, "correct")?) {
                errors += 1;
            }
        }
        for v in &cohort {
            duplicates.push(item(v, "duplicates")?.clone());
        }
        for v in &cohort {
            if !truthy(item(v, "correct")?) {
                healthy = false;
                break;
            }
        }
        for v in &cohort {
            latency.push(item(v, "latency_ms")?.clone());
        }
        let p95 = py::extreme(latency.iter(), true)?.clone();
        a = with(
            &a,
            json!({
                "samples": cohort.len(), "errors": errors, "duplicates": py::sum(duplicates.iter())?,
                "healthy": healthy, "p95": p95,
            }),
        );
    } else {
        let mut fields: Vec<&str> = vec![
            "release",
            "event",
            "samples",
            "errors",
            "p95",
            "duplicates",
            "healthy",
        ];
        if truthy(get(&manifest, "reproductions")?) {
            fields.push("checkout");
        }
        if has(&policy, "telemetry")? {
            fields.extend(["source", "at", "sequence", "cohort", "signature"]);
            delivery_transport_authenticate_sample(c, &p, &r, &a)?;
        }
        require(
            keys(&a)?.iter().all(|k| fields.contains(&k.as_str())),
            "invalid_telemetry",
            "unregistered fields",
        )?;
    }
    let limit = json!(9_007_199_254_740_991i64);
    for field in ["samples", "errors", "duplicates"] {
        if let Some(v) = dict(&a)?.get(field) {
            let ok = is_int(v) && py::le(&json!(0), v)? && py::le(v, &limit)?;
            require(ok, "invalid_telemetry", field)?;
        }
    }
    if let Some(samples) = dict(&a)?.get("samples") {
        let ok = py::le(&get_or(&a, "errors", json!(0))?, samples)?
            && py::le(&get_or(&a, "duplicates", json!(0))?, samples)?;
        require(ok, "invalid_telemetry", "counts exceed samples")?;
    }
    if let Some(healthy) = dict(&a)?.get("healthy") {
        require(healthy.is_boolean(), "invalid_telemetry", "healthy")?;
    }
    if let Some(value) = dict(&a)?.get("p95") {
        let ok = value.is_number()
            && py::le(&json!(0), value)?
            && py::le(value, &limit)?
            && value.as_f64().is_some_and(f64::is_finite);
        require(ok, "invalid_telemetry", "p95")?;
    }
    put(
        c,
        "observation",
        &json!(key),
        json!({
            "project": item(&r, "project")?, "release": item(&r, "id")?, "sample": a,
            "request_data": original, "observer": c.actor,
        }),
        &Value::Null,
    )?;
    let outcome = super::economy_replay::observe(c, &r, &a)?;
    let complete = ["samples", "errors", "p95", "duplicates", "healthy"]
        .iter()
        .all(|k| dict(&a).is_ok_and(|m| m.contains_key(*k)));
    let flag = get(&r, "flag")?;
    if truthy(flag) && !py::lt(&json!(now()), item(flag, "expires")?)? {
        return rollback(c, &r, "expired canary", false);
    }
    if is(&outcome, "regression") {
        return rollback(c, &r, "checkout regression", true);
    }
    let number = |k: &str| -> Result<Value, Error> { get_or(&a, k, json!(0)) };
    let mut regression =
        get(&a, "healthy")? == &json!(false) || py::lt(&json!(0), &number("duplicates")?)?;
    if !regression && complete && py::lt(&json!(0), item(&a, "samples")?)? {
        let rate = py::truediv(item(&a, "errors")?, item(&a, "samples")?)?;
        regression = py::lt(&json!(0.02), &rate)? || py::lt(&json!(1000), item(&a, "p95")?)?;
    }
    if !regression {
        let gated = has(&manifest, "rollout")?
            || py::within(
                &get_or(&policy, "required", json!([]))?,
                &json!(rollout::CONTROL),
            )?;
        if gated {
            regression = py::lt(&json!(1000), &number("p95")?)?;
            if !regression && py::lt(&json!(0), &number("samples")?)? {
                let errors = py::mul(&number("errors")?, &json!(100))?;
                let samples = py::mul(&json!(2), item(&a, "samples")?)?;
                regression = py::lt(&samples, &errors)?;
            }
        }
    }
    if regression {
        return rollback(c, &r, "health regression", true);
    }
    if is(item(&r, "state")?, "active") {
        return Ok(r);
    }
    let few = |a: &Value| -> Result<bool, Error> {
        Ok(!complete || py::lt(item(a, "samples")?, &json!(minimum))?)
    };
    if has(&policy, "remote_target")?
        && has(&manifest, "rollout")?
        && (outcome == json!(false) || few(&a)?)
    {
        // The local gateway can pause exposure. A remote target must explicitly restore it.
        return rollback(c, &r, "insufficient remote telemetry", false);
    }
    if outcome == json!(false) {
        return put(
            c,
            "release",
            item(&r, "id")?,
            with(
                &r,
                json!({"state": "paused", "reason": "insufficient exposure"}),
            ),
            &Value::Null,
        );
    }
    if few(&a)? {
        return put(
            c,
            "release",
            item(&r, "id")?,
            with(
                &r,
                json!({"state": "paused", "reason": "insufficient telemetry"}),
            ),
            &Value::Null,
        );
    }
    let t = c.need_value("ticket", item(&manifest, "ticket")?)?;
    let scope = get_or(&manifest, "rollout", manifest.clone())?;
    require(
        has(&scope, "acceptance")?,
        "acceptance_reverification_required",
        "",
    )?;
    if has(&manifest, "rollout")? {
        if let Err(exc) = rollout::current(c, &r, false) {
            if py::is_error(&exc) && exc.code == "target_unhealthy" {
                return rollback(c, &r, "unhealthy target", false);
            }
            return Err(exc);
        }
        if !rollout::complete(c, &r)? {
            return Ok(with(&r, json!({"reason": "post-deploy checks pending"})));
        }
        if has(&policy, "telemetry")? {
            rollout::after_checks(c, &r, &a)?;
        }
    }
    let mut current = same(
        item(&manifest, "intent")?,
        &super::knowledge::pins(c, &t, None)?,
    );
    if current {
        current = !work_blockers(c, &t, false)?;
    }
    if current {
        current = same(
            item(&scope, "acceptance")?,
            &ticket_refinement_fingerprint(&t)?,
        );
    }
    require(current, "stale_intent", "")?;
    let project = c.need_value("project", item(&r, "project")?)?;
    require(
        same(item(&manifest, "pins")?, &heads(&project)?),
        "stale_candidate",
        "",
    )?;
    let cand = c.need_value("candidate", item(&manifest, "candidate")?)?;
    let project = c.need_value("project", item(&r, "project")?)?;
    let (_, reconciliation) = reconcile(c, &project, &cand, item(&manifest, "previous")?, false)?;
    require(
        same(&reconciliation, item(&manifest, "reconciliation")?),
        "stale_companion",
        "",
    )?;
    let proof = c.need_value("proof", item(&cand, "id")?)?;
    review_remote(c, &p, &proof)?;
    if !has(&manifest, "rollout")? {
        let gate = code_review_gate(c, &p, &cand)?;
        require(
            same(get(&gate, "code_review")?, get(&manifest, "code_review")?),
            "review_changed",
            "",
        )?;
        require(
            same(&production(c, &r, false)?, item(&r, "receipt")?),
            "target_mismatch",
            "",
        )?;
    }
    let experiment = get(&t, "experiment")?;
    if truthy(experiment)
        && c.get_value("experiment", experiment)?
            .is_some_and(|v| truthy(&v))
    {
        return economy_learn_healthy(c, &r, &t, &a);
    }
    let result = if has(&manifest, "rollout")? && has(&policy, "remote_target")? {
        let result = rollout::activate_remote(c, &r, &json!(key), false)?;
        if !is(item(&result, "state")?, "active") {
            return Ok(result);
        }
        result
    } else {
        activate(c, &with(&r, json!({"reason": "healthy cohort"})))?
    };
    if is(get(&t, "state")?, "observing") && same(get(&t, "release")?, item(&r, "id")?) {
        work_transition(c, &t, "completed", "healthy cohort", &json!({}))?;
    }
    Ok(result)
}

// ---- Local SQLite schema evolution.

static IDENTIFIER: LazyLock<crate::pylib::re::Regex> =
    LazyLock::new(|| crate::pylib::re::Regex::new(r"[A-Za-z_][A-Za-z0-9_]*"));

/// `evolve(c, a)`: explicit local SQLite target only. Column copy is reversible until retirement.
fn evolve(c: &mut Store, a: &Value) -> Result<Value, Error> {
    use rusqlite::{OptionalExtension, params};
    let p = c.need_value("project", item(a, "project")?)?;
    let path = c
        .home
        .join("targets")
        .join(safe(item(&p, "id")?)?)
        .join("data.sqlite");
    require(
        is_file(&path)
            && !is_symlink(&path)
            && truthy(get(item(&p, "policy")?, "sqlite_migrations")?),
        "schema_authority",
        "",
    )?;
    let mut names = Vec::new();
    for k in ["table", "key", "old", "new"] {
        names.push(safe(item(a, k)?)?);
    }
    require(
        names.iter().all(|v| IDENTIFIER.fullmatch(v).is_some()),
        "invalid_identifier",
        "",
    )?;
    let (table, key, old, new) = (&names[0], &names[1], &names[2], &names[3]);
    let ident = hashed(&json!([item(&p, "id")?, table, key, old, new]))?;
    let action = item(a, "action")?.clone();
    let sql = py::sql_error;
    let mut db = rusqlite::Connection::open(&path).map_err(sql)?;
    let tx = db
        .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
        .map_err(sql)?;
    tx.execute(
        "CREATE TABLE IF NOT EXISTS _mw_schema(id TEXT PRIMARY KEY,phase TEXT,switched INTEGER)",
        [],
    )
    .map_err(sql)?;
    let found: Option<(rusqlite::types::Value, rusqlite::types::Value)> = tx
        .query_row(
            "SELECT phase,switched FROM _mw_schema WHERE id=?",
            params![ident],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()
        .map_err(sql)?;
    let column = |v: rusqlite::types::Value| -> Result<Value, Error> {
        use rusqlite::types::Value as Sql;
        Ok(match v {
            Sql::Null => Value::Null,
            Sql::Integer(i) => json!(i),
            Sql::Real(f) => json!(f),
            Sql::Text(s) => json!(s),
            Sql::Blob(_) => return Err(Error::new(FALLBACK, "blob in _mw_schema")),
        })
    };
    let (mut phase, mut at) = match found {
        Some((phase, at)) => (column(phase)?, column(at)?),
        None => (json!("initial"), json!(0)),
    };
    let unreconciled = |tx: &rusqlite::Transaction| -> Result<bool, Error> {
        tx.query_row(
            &format!("SELECT 1 FROM {table} WHERE {old} IS NOT {new}"),
            [],
            |_| Ok(()),
        )
        .optional()
        .map(|r| r.is_some())
        .map_err(sql)
    };
    if is(&action, "expand") && is(&phase, "initial") {
        let mut columns: Vec<(String, String, i64)> = Vec::new();
        {
            let mut stmt = tx
                .prepare(&format!("PRAGMA table_info({table})"))
                .map_err(sql)?;
            let rows = stmt
                .query_map([], |r| {
                    Ok((
                        r.get::<_, String>(1)?,
                        r.get::<_, Option<String>>(2)?.unwrap_or_default(),
                        r.get::<_, i64>(5)?,
                    ))
                })
                .map_err(sql)?;
            for row in rows {
                let row = row.map_err(sql)?;
                match columns.iter_mut().find(|c| c.0 == row.0) {
                    Some(c) => *c = row,
                    None => columns.push(row),
                }
            }
        }
        let primary: Vec<&String> = columns.iter().filter(|c| c.2 != 0).map(|c| &c.0).collect();
        require(
            key != old
                && columns.iter().any(|c| &c.0 == old)
                && !columns.iter().any(|c| &c.0 == new)
                && primary == vec![key],
            "incompatible_schema",
            "",
        )?;
        // Match the original SQLite affinity. Never splice a user-supplied type into DDL.
        let declared = &columns.iter().find(|c| &c.0 == old).expect("column").1;
        let kind = crate::pylib::text::upper(declared);
        let affinity = [
            ("INT", "INTEGER"),
            ("CHAR", "TEXT"),
            ("CLOB", "TEXT"),
            ("TEXT", "TEXT"),
            ("BLOB", "BLOB"),
            ("REAL", "REAL"),
            ("FLOA", "REAL"),
            ("DOUB", "REAL"),
        ]
        .iter()
        .find(|(token, _)| kind.contains(token))
        .map(|(_, aff)| *aff)
        .unwrap_or(if kind.is_empty() { "BLOB" } else { "NUMERIC" });
        tx.execute(
            &format!("ALTER TABLE {table} ADD COLUMN {new} {affinity}"),
            [],
        )
        .map_err(sql)?;
        // Either client can supply the value. Two different non-null values on
        // insert, or conflicting edits on both sides, must abort the write.
        tx.execute(
            &format!(
                "
                CREATE TRIGGER mw{ident}i AFTER INSERT ON {table}
                WHEN NEW.{old} IS NOT NEW.{new} BEGIN
                SELECT RAISE(ABORT,'conflicting migration values')
                    WHERE NEW.{old} IS NOT NULL AND NEW.{new} IS NOT NULL;
                UPDATE {table} SET {old}=coalesce(NEW.{old},NEW.{new}),
                                   {new}=coalesce(NEW.{old},NEW.{new})
                    WHERE {key}=NEW.{key};
                END"
            ),
            [],
        )
        .map_err(sql)?;
        tx.execute(
            &format!(
                "
                CREATE TRIGGER mw{ident}u AFTER UPDATE OF {old},{new} ON {table}
                WHEN NEW.{old} IS NOT NEW.{new} BEGIN
                SELECT RAISE(ABORT,'conflicting migration edits')
                    WHERE NEW.{old} IS NOT OLD.{old} AND NEW.{new} IS NOT OLD.{new};
                UPDATE {table} SET
                    {old}=CASE WHEN NEW.{new} IS NOT OLD.{new} THEN NEW.{new} ELSE NEW.{old} END,
                    {new}=CASE WHEN NEW.{new} IS NOT OLD.{new} THEN NEW.{new} ELSE NEW.{old} END
                    WHERE {key}=NEW.{key};
                END"
            ),
            [],
        )
        .map_err(sql)?;
        phase = json!("copy");
    } else if is(&action, "backfill") && is(&phase, "copy") {
        let batch = get_or(a, "batch", json!(100))?;
        let Some(batch) = batch.as_i64().filter(|_| is_int(&batch)) else {
            // Floats, booleans and other types bind or compare in ways left to Python.
            return Err(Error::new(FALLBACK, "non-integer batch"));
        };
        tx.execute(
            &format!(
                "UPDATE {table} SET {new}={old} WHERE {key} IN (SELECT {key} FROM {table} WHERE {old} IS NOT {new} LIMIT ?)"
            ),
            params![batch.clamp(1, 1000)],
        )
        .map_err(sql)?;
    } else if is(&action, "switch") && is(&phase, "copy") {
        require(!unreconciled(&tx)?, "unreconciled", "")?;
        phase = json!("switched");
        at = json!(now());
    } else if is(&action, "rollback") && is(&phase, "switched") {
        require(!unreconciled(&tx)?, "unreconciled", "")?;
        phase = json!("copy");
        at = json!(0);
    } else if is(&action, "retire") && is(&phase, "switched") {
        let window = get_or(item(&p, "policy")?, "recovery_window", json!(86400))?;
        let waited = py::le(&window, &py::sub(&json!(now()), &at)?)?
            && get(a, "irreversible")? == &json!(true);
        require(waited, "recovery_window", "")?;
        require(!unreconciled(&tx)?, "unreconciled", "")?;
        for suffix in ["i", "u"] {
            tx.execute(&format!("DROP TRIGGER mw{ident}{suffix}"), [])
                .map_err(sql)?;
        }
        tx.execute(&format!("ALTER TABLE {table} DROP COLUMN {old}"), [])
            .map_err(sql)?;
        phase = json!("retired");
    } else {
        return Err(Error::new("invalid_transition", ""));
    }
    tx.execute(
        "INSERT OR REPLACE INTO _mw_schema VALUES (?,?,?)",
        params![ident, py::sql_param(&phase)?, py::sql_param(&at)?],
    )
    .map_err(sql)?;
    let remain: i64 = if is(&phase, "retired") {
        0
    } else {
        tx.query_row(
            &format!("SELECT COUNT(*) FROM {table} WHERE {old} IS NOT {new}"),
            [],
            |r| r.get(0),
        )
        .map_err(sql)?
    };
    tx.commit().map_err(sql)?;
    drop(db);
    let read = if one_of(&phase, &["switched", "retired"]) {
        new
    } else {
        old
    };
    put(
        c,
        "schema",
        &json!(ident),
        json!({"project": item(&p, "id")?, "phase": phase, "remaining": remain, "read": read}),
        &Value::Null,
    )
}

// ---- Operations.

/// Python `int(x)` for the gateway TTL.
fn int_of(v: &Value) -> Result<i64, Error> {
    match v {
        Value::Bool(b) => Ok(i64::from(*b)),
        Value::Number(n) => match n.as_i64() {
            Some(i) if !n.is_f64() => Ok(i),
            _ => {
                let f = n
                    .as_f64()
                    .ok_or_else(|| Error::new(FALLBACK, "wide integer"))?;
                if f.abs() >= 9.2e18 {
                    return Err(Error::new(FALLBACK, "wide integer"));
                }
                Ok(f.trunc() as i64)
            }
        },
        Value::String(s) => {
            let t = py::strip(s);
            let digits = t.strip_prefix(['+', '-']).unwrap_or(t);
            let ok = !digits.is_empty()
                && !digits.starts_with('_')
                && !digits.ends_with('_')
                && !digits.contains("__")
                && digits.chars().all(|ch| ch.is_ascii_digit() || ch == '_');
            if !ok {
                return Err(Error::raised("ValueError"));
            }
            t.replace('_', "")
                .parse::<i64>()
                .map_err(|_| Error::new(FALLBACK, "wide integer"))
        }
        _ => Err(Error::raised("TypeError")),
    }
}

/// `secrets.token_urlsafe(32)`.
fn token_urlsafe() -> Result<String, Error> {
    let mut bytes = [0u8; 32];
    std::fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut bytes))
        .map_err(|e| os_err(&e))?;
    Ok(super::replay_bundle::b64encode(&bytes)
        .replace('+', "-")
        .replace('/', "_")
        .trim_end_matches('=')
        .to_string())
}

fn gateway(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let p = c.need_value("project", item(a, "project")?)?;
    let policy = item(&p, "policy")?.clone();
    require(
        c.role == "owner"
            && truthy(item(&p, "managed")?)
            && truthy(get(&policy, "product")?)
            && !truthy(get(&policy, "remote_target")?),
        "local_product_only",
        "",
    )?;
    let sid = uid();
    let ttl = int_of(&get_or(a, "ttl", json!(120))?)?;
    let expires = now() + ttl.clamp(5, 900);
    let subject = safe(item(a, "subject")?)?;
    let booking = get(a, "synthetic_booking")? == &json!(true);
    let allowed = !booking
        || (get(&policy, "synthetic_waitlist")? == &json!(true)
            && py::within(
                &get_or(&policy, "pilot_subjects", json!([]))?,
                &json!(subject),
            )?);
    require(allowed, "denied", "")?;
    let endpoint = checks::private_docker()?;
    let token = token_urlsafe()?;
    let output = PathBuf::from(py::path_arg(text(item(a, "output")?)?)?);
    super::ops_writer::write(&output, token.as_bytes(), true)?;
    let home_dir = std::env::var_os("HOME").ok_or_else(|| Error::raised("KeyError"))?;
    let search = std::env::var_os("PATH").ok_or_else(|| Error::raised("KeyError"))?;
    let python = super::quality_packs::which("python3").unwrap_or_else(|| PathBuf::from("python3"));
    let mut command = Command::new(python);
    command
        .arg("-IB")
        .arg(c.root.join("engine").join("delivery_gateway.py"))
        .arg(&sid)
        .arg(expires.to_string())
        .env_clear()
        .env("PATH", search)
        .env("MW_HOME", &c.home)
        .env("HOME", home_dir)
        .env("DOCKER_HOST", OsString::from(&endpoint))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    // SAFETY: setsid is async-signal-safe and takes no arguments (`start_new_session=True`).
    #[allow(unsafe_code)]
    unsafe {
        std::os::unix::process::CommandExt::pre_exec(&mut command, || {
            libc::setsid();
            Ok(())
        });
    }
    let mut process = command.spawn().map_err(|e| os_err(&e))?;
    if let Some(mut stdin) = process.stdin.take() {
        stdin
            .write_all(format!("{token}\n").as_bytes())
            .map_err(|e| os_err(&e))?;
    }
    let mut line = Vec::new();
    if let Some(mut stdout) = process.stdout.take() {
        let mut byte = [0u8; 1];
        while stdout.read(&mut byte).map_err(|e| os_err(&e))? == 1 {
            line.push(byte[0]);
            if byte[0] == b'\n' {
                break;
            }
        }
    }
    let port = py_int(py::decode(&line)?)?;
    put(
        c,
        "gateway",
        &json!(sid),
        json!({
            "project": item(&p, "id")?, "token_hash": hashed(&json!(token))?, "subject": subject,
            "synthetic_booking": booking, "url": format!("http://127.0.0.1:{port}"),
            "enabled": true, "expires": expires,
        }),
        &Value::Null,
    )
}

/// `Path.rglob("*")` as Python 3.14 walks it: the root's entries, then each folder's entries as
/// folders are found, without following links to folders.
fn rglob(root: &Path) -> Vec<PathBuf> {
    let mut out = Vec::new();
    let scan = |dir: &Path| -> Vec<(PathBuf, bool)> {
        match std::fs::read_dir(dir) {
            Ok(entries) => entries
                .flatten()
                .map(|e| {
                    let is_dir = e.file_type().is_ok_and(|t| t.is_dir());
                    (e.path(), is_dir)
                })
                .collect(),
            Err(_) => Vec::new(),
        }
    };
    out.extend(scan(root).into_iter().map(|(p, _)| p));
    let mut stack = vec![root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        for (path, is_dir) in scan(&dir) {
            if is_dir {
                out.extend(scan(&path).into_iter().map(|(p, _)| p));
                stack.push(path);
            }
        }
    }
    out
}

fn check_edit(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let started = monotonic();
    let w = c.need_value("workspace", item(a, "attempt")?)?;
    validate(&w, None)?;
    let stage = get_or(a, "stage", json!("edit"))?;
    require(
        one_of(&stage, &["edit", "staged", "push"]),
        "invalid_stage",
        "",
    )?;
    let p = c.need_value("project", item(&w, "project")?)?;
    let files = if is(&stage, "edit") {
        let mut files = Vec::new();
        for (n, path) in dict(item(&w, "paths")?)? {
            let root = PathBuf::from(text(path)?);
            for entry in rglob(&root) {
                if is_file(&entry) && !is_symlink(&entry) && file_name(&entry) != ".git" {
                    let relative = entry.strip_prefix(&root).unwrap_or(&entry);
                    let relative = std::os::unix::ffi::OsStrExt::as_bytes(relative.as_os_str());
                    let name = format!("{n}/{}", delivery_inputs::path_text(relative)?);
                    let data = read_bytes(&entry)?;
                    set_file(&mut files, &name, 0o644, data);
                }
            }
        }
        files
    } else {
        let mut pins = Map::new();
        for (n, path) in dict(item(&w, "paths")?)? {
            let path = text(path)?;
            let pin = if is(&stage, "staged") {
                git(path, &["write-tree"])?
            } else {
                git(path, &["rev-parse", "HEAD"])?
            };
            pins.insert(n.clone(), json!(pin));
        }
        let project = with(&p, json!({"mirrors": item(&w, "paths")?}));
        source(&project, &Value::Object(pins))?
    };
    let mut result = checks::scan(&files, item(&p, "policy")?)?;
    let old = inherited(
        &p,
        &files,
        &mut result,
        item(&w, "bases")?,
        item(&p, "policy")?,
    )?;
    result["inherited"] = json!(old.iter().take(40).cloned().collect::<Vec<_>>());
    result["inherited_count"] = json!(old.len());
    let root = c.root.clone();
    if truthy(item(&super::quality::plan(&root, &p, false)?, "packs")?) {
        result["quality"] = super::quality::scan(
            c,
            &p,
            &body(&files),
            &json!({}),
            item(&w, "bases")?,
            &json!("history"),
            &Value::Null,
            true,
            false,
        )?;
    }
    Ok(with(
        &result,
        json!({
            "stage": stage, "elapsed": monotonic() - started, "authority": "feedback",
            "remote_submissions": 0,
        }),
    ))
}

fn correct(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let r = c.need_value("release", item(a, "release")?)?;
    require(
        c.role == "owner" && one_of(item(&r, "state")?, &["active", "retired"]),
        "not_serving",
        "",
    )?;
    let changes_list = list(item(item(&r, "manifest")?, "changes")?)?;
    let mut matched = Vec::new();
    for v in &changes_list {
        let id = item(v, "id")?;
        let audience = item(v, "audience")?;
        if same(id, &get_or(a, "change", id.clone())?)
            && same(audience, &get_or(a, "audience", audience.clone())?)
        {
            matched.push(v.clone());
        }
    }
    require(matched.len() == 1, "ambiguous_change", "")?;
    let change = matched.remove(0);
    let key = hashed(&change)?;
    let record = get_record(c, "correction", item(&r, "id")?)?;
    let mut edits = dict(&get_or(&record, "entries", json!({}))?)?.clone();
    let edit = validate_note(item(a, "note")?)?;
    let prior = item(&change, "note")?.clone();
    let mandatory = ["action", "restriction", "deadline", "migration", "es"];
    let mut needed: BTreeSet<String> = keys(&prior)?.into_iter().collect();
    if let Some(v) = edits.get(&key) {
        needed.extend(keys(v)?);
    }
    let edit_keys = keys(&edit)?;
    require(
        needed
            .iter()
            .filter(|k| mandatory.contains(&k.as_str()))
            .all(|k| edit_keys.contains(k)),
        "incomplete_correction",
        "",
    )?;
    let project = c.need_value("project", item(&r, "project")?)?;
    let policy = item(&project, "policy")?.clone();
    let contract = note_contract(&policy, item(&change, "id")?)?;
    let approved = match &contract {
        Some(contract) => {
            let audience = item(&change, "audience")?;
            let mut ok = same(&get_or(contract, "audience", json!("public"))?, audience)
                && same(
                    &get_or(item(a, "note")?, "audience", audience.clone())?,
                    audience,
                )
                && same(&validate_note(get(contract, "note")?)?, &prior);
            if ok {
                // `edit in [prior, *(validate_note(v) for v in corrections)]` builds the whole list.
                let mut allowed = vec![prior.clone()];
                for v in list(&get_or(contract, "corrections", json!([]))?)? {
                    allowed.push(validate_note(&v)?);
                }
                ok = allowed.iter().any(|v| same(&edit, v));
            }
            ok
        }
        None => false,
    };
    require_v(approved, "unapproved_claim", item(&change, "id")?)?;
    let contract = contract.expect("contract");
    // An editorial amendment cannot borrow evidence from a newer version.
    authenticate(c, &r)?;
    let proof = c.need_value("verification", item(item(&r, "manifest")?, "run")?)?;
    let mut required: BTreeSet<String> = BTreeSet::new();
    for v in list(item(&contract, "checks")?)?
        .into_iter()
        .chain(list(item(&change, "checks")?)?)
    {
        required.insert(text(&v)?.to_string());
    }
    let mut verified = truthy(item(&proof, "passed")?)
        && same(
            item(item(&proof, "manifest")?, "artifact")?,
            item(item(&r, "manifest")?, "artifact")?,
        )
        && list(item(item(&proof, "manifest")?, "changes")?)?
            .iter()
            .any(|v| same(v, &change));
    if verified {
        let accepted = list(item(item(&proof, "review")?, "accepted")?)?;
        verified = required.iter().all(|r| accepted.iter().any(|a| is(a, r)));
    }
    require_v(verified, "unverified_note", item(&change, "id")?)?;
    edits.insert(key.clone(), edit);
    let mut approvals = dict(&get_or(&record, "approvals", json!({}))?)?.clone();
    approvals.insert(
        key,
        json!({"contract": hashed(&contract)?, "checks": required.into_iter().collect::<Vec<_>>()}),
    );
    put(
        c,
        "correction",
        item(&r, "id")?,
        json!({
            "entries": edits, "project": item(&r, "project")?, "approvals": approvals,
            "run": item(&proof, "run")?,
        }),
        item(a, "expected")?,
    )
}

fn notes(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    let audience = get_or(a, "audience", json!("public"))?;
    require(is(&audience, "public") || c.role == "owner", "audience", "")?;
    let release = if op == "notes.feed" {
        get(a, "release")?.clone()
    } else {
        Value::Null
    };
    let entries = feed(c, item(a, "project")?, &audience, &release)?;
    if op == "notes.feed" {
        return Ok(json!({"schema": 1, "history": entries}));
    }
    let fmt = get_or(a, "format", json!("digest"))?;
    require(
        one_of(&fmt, &["digest", "blog", "notification", "email"]),
        "format",
        "",
    )?;
    let fmt_s = text(&fmt)?.to_string();
    // News and notifications concern only the current serving release.
    // Never replay prior announcements just because the version advanced.
    let selected: Vec<Value> = if fmt_s == "digest" {
        entries.clone()
    } else {
        entries.iter().take(1).cloned().collect()
    };
    let language = get_or(a, "language", json!("en"))?;
    require(one_of(&language, &["en", "es"]), "language", "")?;
    let spanish = is(&language, "es");
    let mut lines: Vec<String> = Vec::new();
    for entry in &selected {
        let version = text(item(entry, "version")?)?;
        let heading = format!(
            "{}{version} · {}",
            if spanish { "Versión " } else { "Version " },
            text(item(entry, "date")?)?
        );
        for note in list(item(entry, "notes")?)? {
            let mut note = note;
            if spanish {
                require(has(&note, "es")?, "missing_translation", "")?;
                note = item(&note, "es")?.clone();
            }
            let mut parts = Vec::new();
            for k in ["body", "action", "restriction", "migration", "deadline"] {
                if has(&note, k)? {
                    parts.push(text(item(&note, k)?)?.to_string());
                }
            }
            let body = parts.join("\n");
            let title = text(item(&note, "title")?)?;
            lines.push(match fmt_s.as_str() {
                "notification" => format!("v{version} · {title}"),
                "blog" => format!("{title}\n{heading}\n\n{body}"),
                "email" => format!("{title}\n{body}"),
                _ => format!("{heading}\n{title}\n{body}"),
            });
        }
    }
    if fmt_s == "email" && !lines.is_empty() {
        let first = text(item(&entries[0], "version")?)?;
        let lead = if spanish {
            "Novedades de "
        } else {
            "What’s new in "
        };
        lines.insert(0, format!("{lead}{first}"));
    }
    let body = lines.join("\n\n");
    let id = hashed(&json!([fmt, language, audience, selected, body]))?;
    Ok(json!({"format": fmt, "language": language, "body": body, "id": id, "sent": false}))
}

/// The project a request names through `project`, `release` or `candidate`, where it exists.
fn named_project(c: &Store, a: &Value) -> Option<Value> {
    let a = a.as_object()?;
    if let Some(id) = a.get("project") {
        return c.get_value("project", id).ok().flatten();
    }
    for kind in ["release", "candidate"] {
        if let Some(id) = a.get(kind) {
            let row = c.get_value(kind, id).ok().flatten()?;
            return c.get_value("project", row.get("project")?).ok().flatten();
        }
    }
    None
}

/// `remote` hands a URL the two HTTP clients could read differently to Python before its first
/// request, which can follow a committed write of the same request (a restoration clock, a pending
/// rollback, a promotion). Its URL is the target's origin and a fixed path of hexadecimal record
/// identities, so decide for the origin here, before any effect.
fn remote_supported(c: &Store, a: &Value) -> Result<(), Error> {
    let origin = named_project(c, a).and_then(|p| {
        let target = p.get("policy")?.get("remote_target")?;
        Some(target.get("origin")?.as_str()?.to_string())
    });
    let Some(origin) = origin else {
        return Ok(());
    };
    let origin = crate::pylib::text::rstrip_chars(&origin, "/");
    let sample = format!("{origin}/releases/{}", "0".repeat(64));
    if super::ops::simple_url(&sample) {
        Ok(())
    } else {
        Err(Error::new(
            FALLBACK,
            "remote URL outside the exact HTTP range",
        ))
    }
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    remote_supported(c, a)?;
    match op {
        "release.history" => {
            let exact = a.as_object().is_some_and(|m| {
                let keys: HashSet<&str> = m
                    .keys()
                    .map(String::as_str)
                    .filter(|k| *k != "accept")
                    .collect();
                keys == HashSet::from(["project", "baseline"])
            });
            require(c.role == "owner" && exact, "denied", "")?;
            let project = c.need_value("project", item(a, "project")?)?;
            let empty = json!([]);
            let accept =
                super::delivery_baseline::names(py::get_opt(a, "accept")?.unwrap_or(&empty))?;
            let review =
                super::delivery_baseline::archive(c, &project, item(a, "baseline")?, &accept)?;
            delivery_baseline_confirm_heads(c, &review)?;
            Ok(review)
        }
        "release.request" => request_release(c, a),
        "git.prepare" => prepare(c, a),
        "git.commit" => commit(c, a),
        "git.land" => land(c, a),
        "git.pr" => c.need_value("pr", item(a, "candidate")?),
        "git.prune" => prune(c, item(a, "attempt")?),
        "check.baseline" => delivery_baseline_measure(c, a),
        "check.plan" => {
            let t = c.need_value("ticket", item(a, "ticket")?)?;
            inspection_plan(c, &t, get(a, "candidate")?)
        }
        "check.edit" => check_edit(c, a),
        "check.exception" => {
            let proof = c.need_value("proof", item(a, "candidate")?)?;
            let mut ok = c.role == "owner" && !truthy(item(&proof, "passed")?);
            if ok {
                ok = truthy(item(a, "reason")?);
            }
            if ok {
                let expires = item(a, "expires")?;
                ok = py::lt(&json!(now()), expires)? && py::le(expires, &json!(now() + 86400))?;
            }
            require(ok, "invalid_exception", "")?;
            put(
                c,
                "exception",
                item(&proof, "id")?,
                json!({
                    "ticket": item(&proof, "ticket")?, "run": item(&proof, "run")?,
                    "reason": item(a, "reason")?, "owner": c.actor, "expires": item(a, "expires")?,
                    "promotion": false,
                }),
                &Value::Null,
            )
        }
        "check.run" => verify(c, a),
        "check.show" => {
            let mut out = Vec::new();
            for r in c.all("verification")? {
                if same(item(&r, "candidate")?, item(a, "candidate")?) {
                    out.push(r);
                }
            }
            Ok(Value::Array(out))
        }
        "check.post_deploy" => rollout::run(c, a),
        "release.run" => promote(c, a),
        "release.reconcile" => reconcile_delivery(c, a),
        "release.observe" => observe(c, a),
        "release.rollback" => {
            let r = c.need_value("release", item(a, "release")?)?;
            let reason = get_or(a, "reason", json!("operator rollback"))?;
            // Python stores any reason as given; Rust keeps reasons as text.
            let Some(reason) = reason.as_str() else {
                return Err(Error::new(FALLBACK, "non-text rollback reason"));
            };
            rollback(c, &r, reason, false)
        }
        "release.cancel_unsent" => delivery_recovery_cancel_unsent(c, a),
        "release.list" => {
            let mut out = Vec::new();
            for r in c.all("release")? {
                if same(item(&r, "project")?, item(a, "project")?) {
                    out.push(r);
                }
            }
            Ok(Value::Array(out))
        }
        "release.readback" => {
            let r = c.need_value("release", item(a, "release")?)?;
            readback(c, &r)
        }
        "release.preview" => {
            let r = c.need_value("release", item(a, "release")?)?;
            let serving = one_of(item(&r, "state")?, &["active", "canary", "paused"])
                && truthy(item(&r, "container")?);
            require(serving, "not_serving", "")?;
            production(c, &r, false)?;
            let path = get_or(a, "path", json!("/"))?;
            checks::response(text(item(&r, "container")?)?, text(&path)?)
        }
        "release.gateway" => gateway(c, a),
        "release.revoke" => {
            let row = c.need_value("gateway", item(a, "gateway")?)?;
            put(
                c,
                "gateway",
                item(&row, "id")?,
                with(&row, json!({"enabled": false})),
                &Value::Null,
            )
        }
        "release.entitle" => {
            let r = c.need_value("release", item(a, "release")?)?;
            let subject = safe(item(a, "subject")?)?;
            let audience = safe(item(a, "audience")?)?;
            let mut serving = c.role == "owner" && is(item(&r, "state")?, "active");
            if serving {
                let d = c.need_value("deployment", item(&r, "project")?)?;
                serving = same(get(&d, "active")?, item(&r, "id")?);
            }
            require(serving, "not_serving", "")?;
            let mut known = audience == "public";
            if !known {
                for v in list(item(item(&r, "manifest")?, "changes")?)? {
                    if is(item(&v, "audience")?, &audience) {
                        known = true;
                        break;
                    }
                }
            }
            require(known, "audience", "")?;
            let key = hashed(&json!([item(&r, "id")?, subject]))?;
            let old = c.get("entitlement", &key)?;
            if let Some(old) = old.filter(truthy)
                && is(item(&old, "audience")?, &audience)
            {
                let expected = item(a, "expected")?;
                let next = py::add(expected, &json!(1))?;
                let rev = item(&old, "rev")?;
                if same(rev, expected) || same(rev, &next) {
                    return Ok(old);
                }
            }
            put(
                c,
                "entitlement",
                &json!(key),
                json!({
                    "project": item(&r, "project")?, "release": item(&r, "id")?,
                    "audience": audience, "subject": subject, "actor": c.actor,
                }),
                item(a, "expected")?,
            )
        }
        "release.stop" => {
            let mut stopped = Vec::new();
            for row in c.all("gateway")? {
                if same(item(&row, "project")?, item(a, "project")?)
                    && truthy(item(&row, "enabled")?)
                {
                    put(
                        c,
                        "gateway",
                        item(&row, "id")?,
                        with(&row, json!({"enabled": false})),
                        &Value::Null,
                    )?;
                }
            }
            for r in c.all("release")? {
                if same(item(&r, "project")?, item(a, "project")?) && truthy(get(&r, "container")?)
                {
                    let name = text(item(&r, "container")?)?;
                    checks::remove(name, None)?;
                    stopped.push(json!(name));
                }
            }
            Ok(json!({"stopped": stopped}))
        }
        "release.correct" => correct(c, a),
        "notes.publish" => {
            let draft = handle(c, "notes.draft", a)?;
            delivery_transport_publish(c, a, &draft)
        }
        "notes.compensate" => delivery_transport_compensate(c, a),
        "notes.feed" | "notes.draft" => notes(c, op, a),
        "schema.evolve" => evolve(c, a),
        _ if super::delivery_environment::OWNER.ops.contains(&op) => {
            super::delivery_environment::handle(c, op, a)
        }
        _ => Err(Error::new("unknown_operation", "")),
    }
}

// ---- Calls into other modules.

fn work_current(c: &mut Store, ticket: &Value) -> Result<Value, Error> {
    super::work::current(c, ticket)
}

/// `bool(work.blockers(c, t, admit))`, with the default `worker="local"`.
fn work_blockers(c: &mut Store, t: &Value, admit: bool) -> Result<bool, Error> {
    let reasons = super::work::blockers(c, t, admit, &json!("local"), false, None)?;
    Ok(!reasons.is_empty())
}

fn work_pending_check(c: &mut Store, t: &Value, slot: &Value, cid: &Value) -> Result<Value, Error> {
    Ok(super::work::pending_check(c, t, slot, cid)?.unwrap_or(Value::Null))
}

/// `work.finish(c, slot, state, why, **fields)`.
fn work_finish(
    c: &mut Store,
    slot: &Value,
    state: &str,
    reason: &str,
    fields: &Value,
) -> Result<Value, Error> {
    super::work::finish(c, slot, state, &json!(reason), fields.clone())
}

/// `work.transition(c, t, state, why, **fields)`.
fn work_transition(
    c: &mut Store,
    t: &Value,
    state: &str,
    reason: &str,
    fields: &Value,
) -> Result<Value, Error> {
    super::work::transition(c, t, state, &json!(reason), fields.clone())
}

/// `work.submit(c, fields, release=release)`.
fn work_submit(c: &mut Store, fields: &Value, release: &Value) -> Result<Value, Error> {
    let options = super::work::Submit {
        release: release.clone(),
        ..Default::default()
    };
    super::work::submit(c, fields, &options)
}

/// `worker_chunks.preflight(delivery_inputs.entries(p, pins, git), limit, storage)`.
fn worker_chunks_preflight(
    p: &Value,
    pins: &Value,
    limit: &Value,
    storage: &Value,
) -> Result<Value, Error> {
    let size = super::worker_chunks::preflight_source(p, pins, &mut git_fn, limit, storage)?;
    Ok(json!(size))
}

fn workspace_storage_settled(c: &mut Store, w: &Value) -> Result<(), Error> {
    super::workspace_storage::settled(c, w).map(|_| ())
}

fn delivery_readiness_contract(policy: &Value) -> Result<Value, Error> {
    super::delivery_readiness::contract(policy)
}

fn delivery_readiness_attach_commands(spec: &mut Value, policy: &Value) -> Result<(), Error> {
    super::delivery_readiness::attach_commands(spec, policy)
}

fn delivery_readiness_failed(c: &Store, project: &Value) -> Result<bool, Error> {
    super::delivery_readiness::failed(c, project)
}

fn delivery_readiness_confirm(c: &Store, run: &Value, expected: &Value) -> Result<(), Error> {
    super::delivery_readiness::confirm(c, run, expected)
}

fn delivery_readiness_seal(c: &Store, run: &mut Value) -> Result<(), Error> {
    super::delivery_readiness::seal(c, run)
}

fn delivery_readiness_record(c: &Store, run: &Value, policy: &Value) -> Result<(), Error> {
    super::delivery_readiness::record(c, run, policy)
}

fn delivery_readiness_confirm_staging(proof: &Value, stage: &Value) -> Result<(), Error> {
    super::delivery_readiness::confirm_staging(proof, stage)
}

fn code_review_policy(policy: &Value) -> Result<Value, Error> {
    super::code_review::policy(policy)
}

fn code_review_gate(c: &mut Store, p: &Value, cand: &Value) -> Result<Value, Error> {
    super::code_review::gate(c, p, cand)
}

fn code_review_confirm(c: &mut Store, p: &Value, pr: &Value) -> Result<(), Error> {
    super::code_review::confirm(c, p, pr)
}

fn transport_attest(
    c: &mut Store,
    p: &Value,
    check: &Value,
    manifest: &Value,
    readback: bool,
) -> Result<Value, Error> {
    super::delivery_transport::attest(c, p, check, manifest, readback)
}

fn delivery_transport_publish(c: &mut Store, a: &Value, draft: &Value) -> Result<Value, Error> {
    super::delivery_transport::publish(c, a, draft)
}

fn delivery_transport_compensate(c: &mut Store, a: &Value) -> Result<Value, Error> {
    super::delivery_transport::compensate(c, a)
}

fn delivery_transport_authenticate_sample(
    c: &mut Store,
    p: &Value,
    r: &Value,
    sample: &Value,
) -> Result<(), Error> {
    super::delivery_transport::authenticate_sample(c, p, r, sample)
}

fn ticket_refinement_plan(c: &mut Store, p: &Value, t: &Value) -> Result<Value, Error> {
    super::ticket_refinement::plan(c, p, t, None)
}

fn ticket_refinement_fingerprint(t: &Value) -> Result<Value, Error> {
    super::ticket_refinement::fingerprint(t)
}

/// `ticket_refinement.review(c, run, files, t, observed, before, authored)`. `authored` is
/// `{path: files.get(path)}`; `matches` treats a missing entry as absent, as Python's `None`.
#[allow(clippy::type_complexity)]
fn ticket_refinement_review(
    c: &mut Store,
    run: &mut Value,
    files: &[(String, i64, Vec<u8>)],
    t: &Value,
    observed: &[Value],
    before: Option<&[(String, i64, Vec<u8>)]>,
    authored: &[(String, Option<(i64, Vec<u8>)>)],
) -> Result<(), Error> {
    let authored: Vec<(String, i64, Vec<u8>)> = authored
        .iter()
        .filter_map(|(name, entry)| {
            entry
                .as_ref()
                .map(|(mode, data)| (name.clone(), *mode, data.clone()))
        })
        .collect();
    super::ticket_refinement::review(c, run, files, t, observed, before, &authored)
}

fn delivery_scope_check_documents(spec: &mut Value, t: &Value, cand: &Value) -> Result<(), Error> {
    super::delivery_scope::check_documents(spec, t, cand)
}

/// `delivery_scope.authorize(c, run, files, policy, fresh, sources)`. Python's `sources` is
/// `None` only when no command compares paths, and only such a command reads it.
fn delivery_scope_authorize(
    c: &mut Store,
    run: &mut Value,
    files: &[(String, i64, Vec<u8>)],
    policy: &Value,
    fresh: bool,
    sources: Option<&[(String, i64, Vec<u8>)]>,
) -> Result<Vec<super::delivery_scope::Planned>, Error> {
    super::delivery_scope::authorize(c, run, files, policy, fresh, sources.unwrap_or(&[]))
}

/// `delivery_scope.execute(c, run, policy, planned, sources)`; `sources` as in `authorize`.
fn delivery_scope_execute(
    c: &mut Store,
    run: &mut Value,
    policy: &Value,
    planned: &[super::delivery_scope::Planned],
    sources: Option<&[(String, i64, Vec<u8>)]>,
) -> Result<(), Error> {
    super::delivery_scope::execute(c, run, policy, planned, sources.unwrap_or(&[]))
}

fn delivery_scope_retain(c: &mut Store, run: &mut Value) -> Result<(), Error> {
    super::delivery_scope::retain(c, run)
}

fn delivery_baseline_approved_archive(
    c: &mut Store,
    p: &Value,
    history: &Value,
) -> Result<Value, Error> {
    super::delivery_baseline::approved_archive(c, p, history)
}

fn delivery_baseline_confirm_heads(c: &mut Store, review: &Value) -> Result<(), Error> {
    super::delivery_baseline::confirm_heads(c, review)
}

fn delivery_baseline_measure(c: &mut Store, a: &Value) -> Result<Value, Error> {
    super::delivery_baseline::measure(c, a)
}

fn delivery_recovery_resume(c: &mut Store, d: &Value, r: &Value) -> Result<Value, Error> {
    super::delivery_recovery::resume(c, d, r)
}

fn delivery_recovery_both(
    c: &mut Store,
    d: &Value,
    active: &Value,
    pending: &Value,
    reason: &str,
) -> Result<Value, Error> {
    super::delivery_recovery::both(c, d, active, pending, reason)
}

/// `delivery_recovery.restore(c, d, r, previous)`, with the default `paired=False`.
fn delivery_recovery_restore(
    c: &mut Store,
    d: &Value,
    r: &Value,
    previous: &Value,
) -> Result<(), Error> {
    super::delivery_recovery::restore(c, d, r, previous, false)
}

fn delivery_recovery_unsent(
    c: &mut Store,
    p: &Value,
    r: &Value,
    cand: &Value,
    suspending: bool,
) -> Result<Value, Error> {
    super::delivery_recovery::unsent(c, p, r, cand, suspending)
}

fn delivery_recovery_cancel_unsent(c: &mut Store, a: &Value) -> Result<Value, Error> {
    super::delivery_recovery::cancel_unsent(c, a)
}

fn publication_observed_base(
    c: &mut Store,
    p: &Value,
    repo: &str,
    base: &Value,
) -> Result<Value, Error> {
    super::publication::observed_base(c, p, repo, base)
}

/// `economy_learn.bind_canary(c, r, t)`; its changes to `r` are not read afterwards.
fn economy_learn_bind_canary(c: &mut Store, r: &Value, t: &Value) -> Result<Value, Error> {
    let mut r = r.clone();
    super::economy_learn::bind_canary(c, &mut r, t)
}

fn economy_learn_healthy(
    c: &mut Store,
    r: &Value,
    t: &Value,
    sample: &Value,
) -> Result<Value, Error> {
    super::economy_learn::healthy(c, r, t, sample)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// `validate_note` against outputs recorded from Python 3.14 (`delivery.validate_note`).
    #[test]
    fn notes_validate_like_python() {
        let cases = [
            (
                json!({"title": "Ok", "body": "Fine text."}),
                Ok(json!({"title": "Ok", "body": "Fine text."})),
            ),
            (json!({"title": "Es MÁS RÁPIDO", "body": "x"}), Err("title")),
            (json!({"title": "instantánea", "body": "x"}), Err("title")),
            (json!({"title": "Instantáneos", "body": "x"}), Err("title")),
            (
                json!({"title": "mas rapido", "body": "x"}),
                Ok(json!({"title": "mas rapido", "body": "x"})),
            ),
            (json!({"title": "Twice as fast", "body": "x"}), Err("title")),
            (json!({"title": "Wait 5 ms", "body": "x"}), Err("title")),
            (json!({"title": "ABC-12 fixed", "body": "x"}), Err("title")),
            (json!({"title": "See https://x", "body": "x"}), Err("title")),
            (json!({"title": " pad", "body": "x"}), Err("title")),
            (
                json!({"title": "T", "body": "B", "es": {"title": "T", "body": "B"}}),
                Ok(json!({"title": "T", "body": "B", "es": {"title": "T", "body": "B"}})),
            ),
            (
                json!({"title": "T", "body": "B", "es": {"title": "T"}}),
                Err("body"),
            ),
            (
                json!({"title": "T", "body": "B", "es": 5}),
                Err("unsafe_note"),
            ),
            (
                json!({"title": "T", "body": "B", "action": ""}),
                Err("action"),
            ),
            (json!({"title": "Accelerating", "body": "x"}), Err("title")),
            (
                json!({"title": "Speedy", "body": "x"}),
                Ok(json!({"title": "Speedy", "body": "x"})),
            ),
            (
                json!({"title": "t", "body": "b", "extra": 1}),
                Ok(json!({"title": "t", "body": "b"})),
            ),
        ];
        for (note, expected) in cases {
            match (validate_note(&note), expected) {
                (Ok(got), Ok(want)) => assert_eq!(got, want, "{note}"),
                (Err(e), Err(message)) => {
                    assert_eq!(
                        (e.code.as_str(), e.text()),
                        ("unsafe_note", message),
                        "{note}"
                    );
                }
                (got, want) => panic!("{note}: {got:?} != {want:?}"),
            }
        }
    }

    #[test]
    fn names_are_safe_like_python() {
        let long = "x".repeat(100);
        for ok in ["a.b-c", "ok_1", long.as_str()] {
            assert_eq!(safe(&json!(ok)).expect(ok), ok);
        }
        let longer = "x".repeat(101);
        for bad in ["..x", "-x", longer.as_str()] {
            let e = safe(&json!(bad)).expect_err(bad);
            assert_eq!((e.code.as_str(), e.text()), ("bad_name", bad));
        }
    }

    /// `hmac.new(b"tok", b"GET\n/releases/x\n" + digest(b"").encode(), "sha256").hexdigest()`.
    #[test]
    fn request_signatures_match_python() {
        let message = format!("GET\n/releases/x\n{}", sha256_hex(b""));
        assert_eq!(
            hmac_hex("tok", &message),
            "5dfc8ef232b7c239067e691f14e6d43e623a4b06cf6c543203710e0304895342"
        );
    }

    /// Python's `int(x)` for the gateway TTL.
    #[test]
    fn ttl_parses_like_int() {
        for (v, want) in [
            (json!(12), 12),
            (json!(12.9), 12),
            (json!(-0.5), 0),
            (json!(true), 1),
            (json!(" 1_000 "), 1000),
            (json!("+7"), 7),
        ] {
            assert_eq!(int_of(&v).expect("int"), want, "{v}");
        }
        for v in [json!("1__0"), json!("_1"), json!("1.5"), json!("")] {
            assert!(
                py::raised(&int_of(&v).expect_err("bad"), "ValueError"),
                "{v}"
            );
        }
        for v in [json!(null), json!([1]), json!({})] {
            assert!(
                py::raised(&int_of(&v).expect_err("bad"), "TypeError"),
                "{v}"
            );
        }
    }
}
