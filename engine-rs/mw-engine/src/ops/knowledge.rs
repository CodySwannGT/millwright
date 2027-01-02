//! Port of `engine/knowledge.py`: project inventory, sourced knowledge and revision-bound intent.
//!
//! Python's `ast` over a client's `.py` sources (`index`) runs as a payload with `python3 -I` that
//! returns JSON (PORTING.md, "What stays Python"). Curated pages and Git commits go through the same
//! `git` command line and environment as Python.
//!
//! Every call `knowledge` makes is in Rust, including `intent`, `readiness`, `feedback`,
//! `ticket_refinement`, `delivery.heads` and `guardrail_inventory`.

use super::Owner;
use super::{
    checkpoint_context, credential_text, delivery_rollout, embedded, execution, index_rows, prose,
    quality, quality_assets, quality_git, quality_inventory, readiness_inventory, scopes,
    ticket_investigation,
};
use crate::py::{self, Dumps};
use crate::pylib::casefold::casefold;
use crate::pylib::re::Regex;
use crate::pylib::text;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require, stored, uid};
use serde_json::{Map, Value, json};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::ffi::{OsStr, OsString};
use std::io::Read as _;
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::LazyLock;
use std::time::{Duration, Instant};

pub const OWNER: Owner = Owner {
    module: "knowledge",
    ops: &[
        "project.create",
        "project.adopt",
        "project.refresh",
        "discover",
        "ontology.impact",
        "project.policy",
        "ontology.rebuild",
        "project.inventory",
        "ontology.index",
        "ontology.search",
        "ontology.ask",
        "ontology.put",
        "ontology.validate",
        "intent.inspect",
        "intent.reconcile",
        "claim.record",
        "decision.ask",
        "decision.answer",
        "decision.revise",
        "prd.put",
        "prd.coverage",
        "context",
    ],
    // `project.adopt` also calls `mission.set` for declared missions.
    calls: &["audit.verify", "mission.set"],
    handle,
};

// ---- Python semantics used throughout.

fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::item(d, key)
}

fn get<'a>(d: &'a Value, key: &str, default: &'a Value) -> Result<&'a Value, Error> {
    py::get_default(d, key, default)
}

/// A `str` operand of `+`: TypeError for anything else.
fn text_of(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// `core.safe(s)` for a value of any type.
pub fn safe(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            mw_store::safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `lane_inventory.branch_name(value)`: a Git branch may contain a slash. Project, ticket and
/// repository IDs may not.
pub fn branch_name(v: &Value) -> Result<String, Error> {
    let text = v.as_str().filter(|s| s.chars().count() <= 200);
    let Some(text) = text else {
        return Err(Error::new("invalid_branch", ""));
    };
    for part in text.split('/') {
        mw_store::safe(part)?;
        require(
            !(part.ends_with('.') || part.ends_with(".lock")),
            "invalid_branch",
            "",
        )?;
    }
    Ok(text.to_string())
}

/// `c.get(kind, id)` for an ID of any type.
fn get_record(c: &Store, kind: &str, id: &Value) -> Result<Option<Value>, Error> {
    c.get_value(kind, id)
}

/// `c.need(kind, id)` for an ID of any type.
fn need(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    c.need_value(kind, id)
}

/// The record key a value names, for writes: Rust keys records by text only.
fn key_text(id: &Value) -> Result<&str, Error> {
    id.as_str()
        .ok_or_else(|| Error::new(FALLBACK, "non-text record key"))
}

fn map_of(v: Value) -> Map<String, Value> {
    match v {
        Value::Object(m) => m,
        _ => Map::new(),
    }
}

/// `c.put(kind, id, data, expected)` for any `expected`: Python checks `expected is None or rev ==
/// expected`.
fn put(c: &Store, kind: &str, id: &str, data: Value, expected: &Value) -> Result<Value, Error> {
    require(c.in_transaction(), "unlocked", "")?;
    let data = map_of(data);
    if expected.is_null() {
        return c.put(kind, id, &data, None);
    }
    let rev = match c.get(kind, id)? {
        Some(v) => get(&v, "rev", &json!(0))?.clone(),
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
    c.put(kind, id, &data, Some(rev))
}

/// `set(x)`: its distinct hashable members, in first-seen order.
fn set_of(v: &Value) -> Result<Vec<Value>, Error> {
    let mut out: Vec<Value> = Vec::new();
    for x in py::iterate(v)? {
        py::hashable(&x)?;
        if !out.iter().any(|y| py::eq(y, &x)) {
            out.push(x);
        }
    }
    Ok(out)
}

/// `a <= b` for sets.
fn subset(a: &[Value], b: &[Value]) -> bool {
    a.iter().all(|x| b.iter().any(|y| py::eq(x, y)))
}

/// `sorted(items)`: TypeError when Python would compare values it cannot order.
fn sorted(mut items: Vec<Value>) -> Result<Vec<Value>, Error> {
    let mut failed = false;
    items.sort_by(|a, b| {
        py::cmp(a, b).unwrap_or_else(|| {
            failed = true;
            std::cmp::Ordering::Equal
        })
    });
    if failed {
        return Err(Error::raised("TypeError"));
    }
    Ok(items)
}

/// `sorted(pairs, key=lambda pair: pair[0])` for keys built as lists (Python tuples).
fn sorted_pairs(mut pairs: Vec<(Value, Value)>) -> Result<Vec<Value>, Error> {
    let mut failed = false;
    pairs.sort_by(|a, b| {
        py::cmp(&a.0, &b.0).unwrap_or_else(|| {
            failed = true;
            std::cmp::Ordering::Equal
        })
    });
    if failed {
        return Err(Error::raised("TypeError"));
    }
    Ok(pairs.into_iter().map(|(_, v)| v).collect())
}

/// `x[start:start+100]` for a list and a non-negative start.
fn page(rows: &Value, start: u64) -> Result<(Value, bool), Error> {
    let Value::Array(rows) = rows else {
        return Err(Error::new(
            FALLBACK,
            "inventory entries that are not a list",
        ));
    };
    let from = usize::try_from(start).unwrap_or(usize::MAX).min(rows.len());
    let to = from.saturating_add(100).min(rows.len());
    let more = (rows.len() as u128) > u128::from(start) + 100;
    Ok((Value::Array(rows[from..to].to_vec()), more))
}

// ---- Git, as `knowledge.git`.

/// `git(path, *args, binary=True)`: run Git in `path` with a fixed configuration and environment.
pub fn run_git<S: AsRef<OsStr>>(path: &Path, args: &[S]) -> Result<Vec<u8>, Error> {
    // `PATH=os.getenv("PATH")`: subprocess refuses a missing value with TypeError.
    let search = std::env::var_os("PATH").ok_or_else(|| Error::raised("TypeError"))?;
    let mut command = Command::new("git");
    command
        .args([
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            // A backup or custody check may begin as soon as the writer
            // returns. Keep automatic housekeeping within this Git command.
            "-c",
            "maintenance.autoDetach=false",
            "-c",
            "gc.autoDetach=false",
            "-c",
            "user.name=Millwright",
            "-c",
            "user.email=local@millwright.invalid",
            "-C",
        ])
        .arg(path)
        .args(args)
        .env_clear()
        .env("PATH", search)
        .env("HOME", "/nonexistent")
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_OPTIONAL_LOCKS", "0")
        .env("GIT_ALLOW_PROTOCOL", "file")
        .env("LC_ALL", "C")
        .stdin(Stdio::inherit())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    // Shadow builds only: commit dates follow the comparison clock, as
    // `engine-rs/shadow/python_entry.py` makes Python's, so both twins write the same commits.
    if let Some(clock) = mw_store::shadow_clock() {
        let stamp = format!("@{clock} +0000");
        command
            .env("GIT_AUTHOR_DATE", &stamp)
            .env("GIT_COMMITTER_DATE", &stamp);
    }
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
    let first = args
        .first()
        .map(|a| a.as_ref().to_string_lossy().into_owned())
        .unwrap_or_default();
    require(status.success(), "git_failed", &first)?;
    Ok(stdout)
}

/// `git(path, *args)`: the output decoded with replacement and stripped.
pub fn git<S: AsRef<OsStr>>(path: &Path, args: &[S]) -> Result<String, Error> {
    let out = run_git(path, args)?;
    Ok(text::strip(&String::from_utf8_lossy(&out)).to_string())
}

// ---- Curated pages.

pub fn page_text(kind: &str, obj: &Value) -> Result<String, Error> {
    let id = text_of(item(obj, "id")?)?;
    let empty = json!("");
    let problem = get(obj, "problem", &empty)?;
    let meaning = text_of(get(obj, "meaning", problem)?)?;
    let dumped = py::dumps(
        obj,
        &Dumps {
            indent: Some(2),
            sort_keys: true,
            ..Dumps::default()
        },
    );
    Ok(format!(
        "# {kind} · {id}\n\n{meaning}\n\n```json\n{dumped}\n```\n"
    ))
}

/// `own_page(c, p)`: whether the page of this project is one that the factory wrote, now or
/// earlier. What somebody edited is not.
pub fn own_page(c: &Store, p: &Value) -> Result<bool, Error> {
    let root = c.home.join("intelligence");
    let id = safe(item(p, "id")?)?;
    let page = root.join(&id).join("project").join(format!("{id}.md"));
    if is_symlink(&page) || !page.is_file() {
        return Ok(false);
    }
    let rel = page
        .strip_prefix(&root)
        .map_err(|_| Error::raised("ValueError"))?
        .to_string_lossy()
        .into_owned();
    if !git(&root, &["status", "--porcelain", "--", &rel])?.is_empty() {
        return Ok(false);
    }
    // `page.read_text()`: UTF-8 with universal newlines.
    let raw = std::fs::read(&page).map_err(|e| py::os_error(&e))?;
    let text = String::from_utf8(raw)
        .map_err(|_| Error::raised("UnicodeDecodeError"))?
        .replace("\r\n", "\n")
        .replace('\r', "\n");
    let mut rows = c
        .db()
        .prepare("select data from events where kind='project' and id=? order by seq desc")
        .map_err(py::sql_error)?;
    let key = key_text(item(p, "id")?)?.to_string();
    let data = rows
        .query_map([key], |r| r.get::<_, String>(0))
        .map_err(py::sql_error)?;
    for row in data {
        let row = row.map_err(py::sql_error)?;
        let event: Value =
            serde_json::from_str(&row).map_err(|_| Error::raised("JSONDecodeError"))?;
        let body = item(&event, "body")?;
        if !py::truthy(body) {
            continue;
        }
        if py::truthy(py::get_opt(body, "project")?.unwrap_or(&Value::Null))
            && page_text("project", body)? == text
        {
            return Ok(true);
        }
    }
    Ok(false)
}

pub fn curate(c: &Store, kind: &str, obj: &Value, root: Option<&Path>) -> Result<Value, Error> {
    let default = c.home.join("intelligence");
    let root = root.unwrap_or(&default);
    if !root.join(".git").is_dir() {
        git(root, &["init", "-b", "main"])?;
    }
    let path = root
        .join(safe(item(obj, "project")?)?)
        .join(safe(&json!(kind))?);
    std::fs::create_dir_all(&path).map_err(|e| py::os_error(&e))?;
    let id = safe(item(obj, "id")?)?;
    let file = path.join(format!("{id}.md"));
    std::fs::write(&file, page_text(kind, obj)?).map_err(|e| py::os_error(&e))?;
    let file = file.into_os_string();
    git(
        root,
        &[OsStr::new("add"), OsStr::new("--"), file.as_os_str()],
    )?;
    let message = OsString::from(format!("{kind} {id}"));
    git(
        root,
        &[
            OsStr::new("commit"),
            OsStr::new("--allow-empty"),
            OsStr::new("-qm"),
            message.as_os_str(),
            OsStr::new("--"),
            file.as_os_str(),
        ],
    )?;
    Ok(obj.clone())
}

/// A private directory beside `dir`, removed when dropped (`tempfile.TemporaryDirectory`). Its name
/// is random and never stored; it does not draw from `core.uid`, as Python's does not.
struct TempDir(PathBuf);

impl TempDir {
    fn new(dir: &Path) -> Result<TempDir, Error> {
        loop {
            let mut bytes = [0u8; 8];
            if let Ok(mut f) = std::fs::File::open("/dev/urandom") {
                let _ = f.read_exact(&mut bytes);
            }
            let name: String = bytes
                .iter()
                .map(|b| char::from(b"abcdefghijklmnopqrstuvwxyz0123456789_"[(*b % 37) as usize]))
                .collect();
            let path = dir.join(format!("tmp{name}"));
            match std::fs::DirBuilder::new().mode(0o700).create(&path) {
                Ok(()) => return Ok(TempDir(path)),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(py::os_error(&e)),
            }
        }
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn is_symlink(p: &Path) -> bool {
    std::fs::symlink_metadata(p).is_ok_and(|m| m.file_type().is_symlink())
}

/// `path.mkdir(mode=mode, exist_ok=True)`.
fn mkdir_exist_ok(path: &Path, mode: u32) -> Result<(), Error> {
    match std::fs::DirBuilder::new().mode(mode).create(path) {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists && path.is_dir() => Ok(()),
        Err(e) => Err(py::os_error(&e)),
    }
}

/// Recreate lost derived pages and history without overwriting locally edited material.
pub fn rebuild(c: &mut Store, project: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    let p = need(c, "project", project)?;
    let journal = crate::call(c, "audit.verify", &json!({}))?;
    let root = c.home.join("intelligence");
    require(!is_symlink(&root), "unsafe_directory", "")?;
    // Every success ends in `index`, which is not all in Rust yet (see `index_ready`). Rust
    // serves the refusals Python gives before its first write and hands the rest to Python
    // before any write of its own: the `mkdir` below only runs here for an existing directory.
    if !root.exists() {
        index_ready(&p)?;
    }
    mkdir_exist_ok(&root, 0o700)?;
    require(!is_symlink(&root.join(".git")), "unsafe_directory", "")?;
    let fresh = !root.join(".git").exists();
    if fresh {
        let mut entries = std::fs::read_dir(&root).map_err(|e| py::os_error(&e))?;
        require(entries.next().is_none(), "untracked_knowledge", "")?;
    } else {
        restore(c, &root, project, false)?;
    }
    index_ready(&p)?;
    // A complete loss affects every project sharing this private Git repository.
    // For a surviving repository restore only missing pages for this project.
    let kinds = ["term", "claim", "decision", "prd", "project"];
    let mut restored: Restored = HashSet::new();
    let mut revisions: i64 = 0;
    if fresh {
        let tmp = TempDir::new(&c.home)?;
        let target = tmp.0.join("wiki");
        std::fs::DirBuilder::new()
            .mode(0o700)
            .create(&target)
            .map_err(|e| py::os_error(&e))?;
        let rows: Vec<(String, String)> = {
            let mut stmt = c
                .db()
                .prepare("SELECT kind,data FROM events ORDER BY seq")
                .map_err(py::sql_error)?;
            let rows = stmt
                .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))
                .map_err(py::sql_error)?;
            rows.collect::<Result<_, _>>().map_err(py::sql_error)?
        };
        for (kind, data) in rows {
            if !kinds.contains(&kind.as_str()) {
                continue;
            }
            let body = stored(&data)?;
            let obj = item(&body, "body")?;
            if !py::truthy(py::get_opt(obj, "project")?.unwrap_or(&Value::Null))
                || !py::truthy(py::get_opt(obj, "id")?.unwrap_or(&Value::Null))
                || py::truthy(py::get_opt(obj, "deleted")?.unwrap_or(&Value::Null))
            {
                continue;
            }
            curate(c, &kind, obj, Some(&target))?;
            revisions += 1;
            restored.insert((
                key_text(item(obj, "project")?)?.to_string(),
                kind.clone(),
                key_text(item(obj, "id")?)?.to_string(),
            ));
        }
        require(revisions > 0, "missing_history", "")?;
        std::fs::rename(&target, &root).map_err(|e| py::os_error(&e))?;
        drop(tmp);
    } else {
        (restored, revisions) = restore(c, &root, project, true)?;
    }
    let result = index(c, &p)?;
    let head = git(&root, &["rev-parse", "HEAD"])?;
    Ok(json!({
        "project": project, "restored": restored.len(), "revisions": revisions, "audit": journal,
        "head": head, "index": result,
    }))
}

/// Restored pages, as `(project, kind, id)`.
type Restored = HashSet<(String, String, String)>;

/// The surviving-repository branch of `rebuild`: restore this project's missing pages. Without
/// `write` it stops at the first page it would write, so `rebuild` can raise the same refusals
/// Python raises before any write.
fn restore(c: &Store, root: &Path, project: &Value, write: bool) -> Result<(Restored, i64), Error> {
    let mut restored = HashSet::new();
    let mut revisions = 0;
    let mut kinds = ["term", "claim", "decision", "prd", "project"];
    kinds.sort();
    for kind in kinds {
        for obj in c.all(kind)? {
            if !py::eq(
                py::get_opt(&obj, "project")?.unwrap_or(&Value::Null),
                project,
            ) {
                continue;
            }
            let file = root
                .join(safe(project)?)
                .join(kind)
                .join(format!("{}.md", safe(item(&obj, "id")?)?));
            let parent = file.parent().expect("parent");
            let grandparent = parent.parent().expect("parent");
            require(
                !(is_symlink(&file) || is_symlink(parent) || is_symlink(grandparent)),
                "unsafe_directory",
                "",
            )?;
            if !file.exists() {
                if !write {
                    return Ok((restored, revisions));
                }
                curate(c, kind, &obj, None)?;
                restored.insert((
                    key_text(project)?.to_string(),
                    kind.to_string(),
                    key_text(item(&obj, "id")?)?.to_string(),
                ));
                revisions += 1;
            }
        }
    }
    Ok((restored, revisions))
}

// ---- Repository inspection and the source index.

pub fn inspect(path: &Value, branch: &Value) -> Result<Value, Error> {
    let Value::String(path) = path else {
        return Err(Error::raised("TypeError"));
    };
    let p = embedded::realpath_with(path, false)?;
    require(p.is_dir(), "source_unavailable", "")?;
    let reference = format!("refs/heads/{}^{{commit}}", text_of(branch)?);
    let head = git(&p, &["rev-parse", "--verify", reference.as_str()])?;
    let history = git(&p, &["log", "--format=%H %ct", "-20", head.as_str(), "--"])?;
    let history: Vec<Value> = text::splitlines(&history)
        .into_iter()
        .map(|l| json!(l))
        .collect();
    let bare = git(&p, &["rev-parse", "--is-bare-repository"])? == "true";
    let mut hooks = Vec::new();
    if let Ok(entries) = std::fs::read_dir(p.join(".git/hooks")) {
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            if !name.ends_with(".sample") {
                hooks.push(json!(name));
            }
        }
    }
    Ok(json!({
        "path": p.to_string_lossy(), "head": head, "history": history, "bare": bare, "hooks": hooks,
    }))
}

/// `PurePosixPath(p)`: its parts and name.
fn parts(p: &str) -> Vec<&str> {
    p.split('/')
        .filter(|s| !s.is_empty() && *s != ".")
        .collect()
}

/// `PurePath.suffix` in Python 3.14: leading dots never start a suffix; a final dot is one.
fn suffix(name: &str) -> &str {
    let rest = name.trim_start_matches('.');
    match rest.rfind('.') {
        Some(i) => &rest[i..],
        None => "",
    }
}

pub fn source_kind(file: &str) -> Option<&'static str> {
    let lower = text::lower(file);
    let all = parts(&lower);
    let name = all.last().copied().unwrap_or("");
    let ext = suffix(name);
    if [
        "package.json",
        "gemfile",
        "cargo.toml",
        "pyproject.toml",
        "go.mod",
        "pom.xml",
        "composer.json",
        "requirements.txt",
        "dockerfile",
    ]
    .contains(&name)
        || name.ends_with(".lock")
        || name.ends_with("-lock.json")
    {
        return Some("dependencies");
    }
    if [".sql", ".graphql", ".prisma", ".proto"].contains(&ext) || all.contains(&"migrations") {
        return Some("schemas");
    }
    if [".md", ".rst", ".adoc"].contains(&ext) {
        return Some("documentation");
    }
    if all.contains(&".github")
        || all.contains(&".circleci")
        || ["jenkinsfile", ".gitlab-ci.yml"].contains(&name)
    {
        return Some("automation");
    }
    None
}

static INDEXED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\.(py|rb|php|go|rs|html|tsx?|jsx?|sql|json|ya?ml|toml|swift|kt|graphql)$")
});
static SECRET_LINE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)(token|password|secret|credential|private.key)"));
static OBSERVED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?i)\b(schema|import|table|route|require|assert|test|interface|enum|from|class|const|",
        r"event|version)\b|[0-9]|^#"
    ))
});

/// Python's `ast` over the indexed `.py` sources, in the client's own language runtime.
const AST: &str = r#"
import ast, json, sys
out = []
for body in json.loads(sys.stdin.buffer.read()):
    rows = []
    try:
        for node in ast.walk(ast.parse(body)):
            if isinstance(
                node,
                (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef, ast.Import, ast.ImportFrom),
            ):
                rows.append([node.lineno, getattr(node, "name", None) or ast.unparse(node),
                             type(node).__name__])
        out.append({"rows": rows})
    except (SyntaxError, ValueError, RecursionError):
        out.append({"rows": rows, "gap": True})
    except Exception as e:
        out.append({"rows": rows, "raised": type(e).__name__})
sys.stdout.write(json.dumps(out))
"#;

/// Run the `ast` payload over Python sources: per source, the rows found and whether it is a gap.
fn python_symbols(bodies: &[String]) -> Result<Vec<Value>, Error> {
    if bodies.is_empty() {
        return Ok(Vec::new());
    }
    let unavailable = || Error::new("executor_unavailable", "python3 ast");
    let mut child = Command::new("python3")
        .args(["-I", "-B", "-c", AST])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| unavailable())?;
    let mut pipe = child.stdin.take().expect("stdin");
    let input = serde_json::to_vec(bodies).map_err(|_| unavailable())?;
    let writer = std::thread::spawn(move || {
        use std::io::Write as _;
        let _ = pipe.write_all(&input);
    });
    let out = child.wait_with_output().map_err(|_| unavailable())?;
    let _ = writer.join();
    let results: Vec<Value> = serde_json::from_slice(&out.stdout)
        .ok()
        .filter(|_| out.status.success())
        .ok_or_else(unavailable)?;
    require(
        results.len() == bodies.len(),
        "executor_unavailable",
        "python3 ast",
    )?;
    Ok(results)
}

/// `credential_text.QUOTED.sub(" ", text)`.
fn quoted_blank(text: &str) -> String {
    let mut out = String::new();
    let mut last = 0;
    for m in credential_text::QUOTED.finditer(text) {
        out.push_str(&text[last..m.start()]);
        out.push(' ');
        last = m.end();
    }
    out.push_str(&text[last..]);
    out
}

fn ends_with_any(s: &str, suffixes: &[&str]) -> bool {
    suffixes.iter().any(|x| s.ends_with(x))
}

/// Whether a file is written prose (`file.lower().endswith(prose.FILES)`).
fn written(file: &str) -> bool {
    let low = text::lower(file);
    prose::FILES.iter().any(|x| low.ends_with(x))
}

/// `_beside(body)`: the lines of code or settings that name a credential, and those around it that
/// may hold its value.
fn beside(body: &str) -> BTreeSet<usize> {
    let mut named: Vec<usize> = credential_text::places(&credential_text::joined(body));
    named.sort_unstable();
    let mut named = named.into_iter().peekable();
    let mut near = BTreeSet::new();
    if named.peek().is_none() {
        return near;
    }
    let (mut start, mut block, mut goes_on) = (0usize, false, false);
    // Over the lines of one command.
    for (i, line) in lines_with_ends(body).into_iter().enumerate() {
        let number = i + 1;
        start += line.chars().count();
        block = block || line.contains("-----BEGIN");
        goes_on = goes_on || block || named.peek().is_some_and(|&n| n < start);
        if goes_on {
            near.extend(number - 1..number + 6);
        }
        goes_on = goes_on && text::rstrip(line).ends_with('\\');
        block = block && !line.contains("-----END");
        while named.peek().is_some_and(|&n| n < start) {
            named.next();
        }
    }
    near
}

/// `body.splitlines(keepends=True)`.
fn lines_with_ends(body: &str) -> Vec<&str> {
    let parts = text::splitlines(body);
    let base = body.as_ptr() as usize;
    let starts: Vec<usize> = parts.iter().map(|p| p.as_ptr() as usize - base).collect();
    starts
        .iter()
        .enumerate()
        .map(|(i, &a)| &body[a..starts.get(i + 1).copied().unwrap_or(body.len())])
        .collect()
}

pub fn index(c: &mut Store, p: &Value) -> Result<Value, Error> {
    let mut withheld = 0usize;
    let mut ordinary = credential_text::Ordinary::new();
    let mut readiness = readiness_inventory::start(&c.root)?;
    readiness["guardrails"] = json!({});
    let mut rows: Vec<Value> = Vec::new();
    let mut gaps: Vec<Value> = Vec::new();
    let mut clients: Vec<Value> = Vec::new();
    let mut sources = Map::new();
    let mut reports = Map::new();
    let mut inventory = Map::new();
    let Value::Object(mirrors) = item(p, "mirrors")? else {
        return Err(Error::raised("AttributeError"));
    };
    let mut mirrors: Vec<(String, Value)> = mirrors
        .iter()
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    mirrors.sort_by(|a, b| a.0.cmp(&b.0));
    let empty = json!({});
    for (name, path) in mirrors {
        let reference = format!("refs/heads/{}", text_of(item(p, "branch")?)?);
        let preserved = py::get_opt(get(p, "preserved_assets", &empty)?, &name)?;
        let preserved = match preserved {
            None | Some(Value::Null) => None,
            Some(Value::Object(m)) => Some(m),
            Some(_) => return Err(Error::new(FALLBACK, "preserved assets are not a dict")),
        };
        let path = text_of(&path)?.to_string();
        let (rev, files, skipped) = quality_git::snapshot(&path, &reference, None, preserved)?;
        reports.insert(
            name.clone(),
            quality_git::inspect_snapshot(&rev, &files, &skipped)?,
        );
        let by_name: embedded::Files = files.iter().cloned().collect();
        readiness_inventory::inspect(
            &mut readiness,
            &c.root,
            &name,
            &path,
            &rev,
            &by_name,
            &skipped,
        )?;
        let empty_policy = json!({});
        let quality_policy = get(item(p, "policy")?, "quality", &empty_policy)?;
        let native = get(quality_policy, "native", &empty_policy)?;
        let report = &reports[&name];
        readiness["guardrails"][&name] = guardrail_capture(&c.root, &files, report, &name, native)?;
        sources.insert(name.clone(), json!(rev));
        // Store locations and content identities separately from observations.
        let mut groups = Map::new();
        // The `.py` sources that reach the `ast` step, analyzed together in one payload.
        let mut bodies = Vec::new();
        for (file, raw) in &files {
            if quality_inventory::PRIVATE.is_match(file)
                || !INDEXED.is_match(file)
                || raw.len() > 512_000
                || !file.ends_with(".py")
            {
                continue;
            }
            bodies.push(String::from_utf8_lossy(raw).into_owned());
        }
        let mut symbols = python_symbols(&bodies)?.into_iter();
        for (file, raw) in &files {
            if quality_inventory::PRIVATE.is_match(file) {
                continue;
            }
            readiness_inventory::observe(&mut readiness, &name, file, raw)?;
            if let Some(group) = source_kind(file) {
                let list = groups.entry(group).or_insert_with(|| json!([]));
                if let Value::Array(list) = list {
                    list.push(json!({"path": file, "sha256": mw_core::sha256_hex(raw)}));
                }
            }
            let reference = |line: Value, shown: Value, kind: &str| {
                json!({"repo": name, "path": file, "revision": rev, "line": line, "text": shown,
                       "kind": kind})
            };
            rows.push(reference(json!(0), json!(file), "file"));
            let written = written(file);
            if !written && !INDEXED.is_match(file) {
                continue;
            }
            if raw.len() > 512_000 {
                gaps.push(json!(file));
                continue;
            }
            let body = String::from_utf8_lossy(raw);
            if ends_with_any(file, &[".html", ".swift", ".kt"]) && !body.contains("release-history")
            {
                clients.push(json!(format!("{name}/{file}")));
            }
            if file.ends_with(".py") {
                let found = symbols
                    .next()
                    .ok_or_else(|| Error::raised("RuntimeError"))?;
                for row in found["rows"].as_array().into_iter().flatten() {
                    rows.push(reference(
                        row[0].clone(),
                        row[1].clone(),
                        row[2].as_str().unwrap_or(""),
                    ));
                }
                if let Some(raised) = found.get("raised").and_then(Value::as_str) {
                    return Err(Error::raised(raised));
                }
                if found.get("gap").is_some() {
                    gaps.push(json!(file));
                }
            }
            let near = if written {
                let mut at = Map::new();
                at.insert("repo".into(), json!(name));
                at.insert("path".into(), json!(file));
                at.insert("revision".into(), json!(rev));
                let (found, titles, near) = prose::rows(&at, &body)?;
                // Every piece counts once here, and so does a file of code below. Some of both
                // come again line by line. A heading that is too long for one is a text of its own
                // on the same line.
                let texts: HashSet<i64> = found.iter().filter_map(|r| r["line"].as_i64()).collect();
                for row in found.iter().chain(
                    titles
                        .iter()
                        .filter(|r| !r["line"].as_i64().is_some_and(|l| texts.contains(&l))),
                ) {
                    if row.get("near").is_none() {
                        ordinary.add(row["text"].as_str().unwrap_or_default());
                    }
                }
                rows.extend(found);
                // Headings and committed lessons are also found line by line.
                if !file.starts_with("docs/millwright/") {
                    rows.extend(titles);
                    continue;
                }
                near
            } else {
                beside(&body)
            };
            let lines = text::splitlines(&body);
            if !written && !ends_with_any(file, &[".json", ".yaml", ".yml", ".toml"]) {
                // In code a value stands in quotes. The rest is what the project calls things.
                let kept: Vec<&str> = lines
                    .iter()
                    .enumerate()
                    .filter(|(i, _)| !near.contains(&(i + 1)))
                    .map(|(_, l)| *l)
                    .collect();
                ordinary.add(&quoted_blank(&kept.join("\n")));
            }
            for (i, line) in lines.into_iter().enumerate() {
                if SECRET_LINE.is_match(line) {
                    continue;
                }
                let stripped = text::strip(line);
                if (file.starts_with("docs/millwright/")
                    && file.ends_with(".md")
                    && !stripped.is_empty())
                    || OBSERVED.is_match(line)
                {
                    let mut row = reference(
                        json!(i + 1),
                        json!(py::slice(stripped, None, Some(200))),
                        "observed",
                    );
                    if near.contains(&(i + 1)) {
                        row["near"] = json!(true);
                    }
                    rows.push(row);
                }
            }
        }
        inventory.insert(name.clone(), Value::Object(groups));
    }
    for row in rows.iter_mut() {
        let Value::Object(row) = row else { continue };
        if !row.remove("near").is_some_and(|v| py::truthy(&v)) {
            continue;
        }
        // Too many gaps could turn a rule around. Then only the name of the credential is left,
        // to be found by.
        let mut shown = Vec::new();
        for k in ["text", "heading"] {
            let Some(Value::String(value)) = row.get(k).filter(|v| py::truthy(v)) else {
                continue;
            };
            let title = k == "heading" || value.starts_with(['#', '=']);
            let text = ordinary
                .hide(value, &[], false, title)
                .filter(|t| !t.is_empty())
                .unwrap_or_else(|| {
                    let names = credential_text::names(value).join(" ");
                    if names.is_empty() {
                        credential_text::MARK.to_string()
                    } else {
                        names
                    }
                });
            shown.push((k, text));
        }
        if shown.iter().any(|(k, t)| row.get(*k) != Some(&json!(t))) {
            for (k, t) in shown {
                row.insert(k.into(), json!(t));
            }
            row.insert("withheld".into(), json!(credential_text::NOTE));
            withheld += 1;
        }
    }
    let sources = Value::Object(sources);
    quality::ingest(c, p, Some(&sources), Some(Value::Object(reports)))?;
    let guardrails = readiness["guardrails"].clone();
    readiness["guardrail_changes"] = guardrail_changes(c, item(p, "id")?, &guardrails)?;
    let blob = |c: &Store, v: &Value| -> Result<String, Error> {
        let text = canonical(v).map_err(|_| Error::raised("ValueError"))?;
        c.blob(text.as_bytes())
    };
    let data = blob(c, &Value::Array(rows.clone()))?;
    let readiness = blob(c, &readiness)?;
    let inventory = blob(c, &Value::Object(inventory))?;
    let record = json!({
        "sources": sources, "rows": rows.len(), "blob": data, "skipped": gaps,
        "withheld": withheld, "verify_version_ui": clients,
        "parser": super::guardrail_inventory::parser(&c.root)?,
        "readiness": readiness, "inventory": inventory,
    });
    put(c, "index", key_text(item(p, "id")?)?, record, &Value::Null)
}

/// `renew(c)`: an index from another version may hold no paragraphs, and its clues do not count
/// until somebody reads the source again. Build one such index again, once, while nothing else
/// waits.
pub fn renew(c: &mut Store) -> Result<(), Error> {
    let mut rows = Vec::new();
    for row in c.all("index")? {
        if py::truthy(py::get_default(&row, "sources", &Value::Null)?) {
            rows.push(row);
        }
    }
    let parser = if rows.is_empty() {
        Value::Null
    } else {
        json!(super::guardrail_inventory::parser(&c.root)?)
    };
    let mut old = None;
    for row in rows {
        if !py::within(&row, &json!("withheld"))?
            || !py::eq(py::get_default(&row, "parser", &Value::Null)?, &parser)
        {
            old = Some(row);
            break;
        }
    }
    let Some(old) = old else {
        return Ok(());
    };
    let id = key_text(item(&old, "id")?)?.to_string();
    // Note the attempt first. The old one still answers, and the next change of the source builds
    // a new one.
    let withheld = py::get_default(&old, "withheld", &Value::Null)?.clone();
    let noted = py::merge(&old, json!({"withheld": withheld, "parser": parser}));
    c.put("index", &id, &map_of(noted), None)?;
    c.unlock()?;
    c.lock()?;
    let sql = |c: &Store, q: &str| c.db().execute_batch(q).map_err(py::sql_error);
    sql(c, "SAVEPOINT renew_index")?;
    let built = need(c, "project", item(&old, "id")?).and_then(|p| index(c, &p));
    let outcome = match built {
        Ok(_) => Ok(()),
        // Whatever a file holds, it must not stop the work of other projects. A case that only
        // Python handles exactly still fails here: the attempt is already committed.
        Err(e) if e.code != FALLBACK => {
            sql(c, "ROLLBACK TO renew_index")?;
            let reason = e.exception.clone().unwrap_or_else(|| e.code.clone());
            c.event("index.deferred", &id, &json!({"reason": reason}))
        }
        Err(e) => Err(e),
    };
    sql(c, "RELEASE renew_index")?;
    outcome
}

/// Whether `index` runs entirely in Rust: it does, for projects with and without mirrors.
pub fn index_ready(p: &Value) -> Result<(), Error> {
    item(p, "mirrors")?;
    Ok(())
}

pub fn mandate(c: &Store) -> Result<String, Error> {
    // Only the platform supplies this short section. Adopted repository text is untrusted.
    embedded::charter(&c.root)
}

/// `shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.sqlite*"))`.
fn copytree(src: &Path, dst: &Path) -> Result<(), Error> {
    let os = |e: std::io::Error| py::os_error(&e);
    std::fs::create_dir_all(dst).map_err(os)?;
    let mut failed = false;
    for entry in std::fs::read_dir(src).map_err(os)? {
        let entry = entry.map_err(os)?;
        let name = entry.file_name();
        let shown = name.to_string_lossy();
        if py::fnmatch::fnmatchcase(&shown, "__pycache__")?
            || py::fnmatch::fnmatchcase(&shown, "*.sqlite*")?
        {
            continue;
        }
        let (from, to) = (src.join(&name), dst.join(&name));
        let copied = match std::fs::metadata(&from) {
            Ok(m) if m.is_dir() => copytree(&from, &to).is_ok(),
            Ok(_) => std::fs::copy(&from, &to).is_ok(),
            Err(_) => false,
        };
        failed |= !copied;
    }
    if let Ok(m) = std::fs::metadata(src) {
        let _ = std::fs::set_permissions(dst, m.permissions());
    }
    if failed {
        return Err(Error::raised("Error"));
    }
    Ok(())
}

pub fn adopt(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    let id = safe(item(a, "id")?)?;
    require(c.get("project", &id)?.is_none(), "exists", "")?;
    let factory = json!("factory");
    let ownership = get(a, "issue_ownership", &factory)?.clone();
    require(
        py::eq(&ownership, &json!("factory")) || py::eq(&ownership, &json!("shared")),
        "invalid_issue_ownership",
        "",
    )?;
    let main = json!("main");
    let branch = branch_name(get(a, "branch", &main)?)?;
    let empty = json!({});
    let policy = get(a, "policy", &empty)?.clone();
    let mut policy = delivery_readiness_enroll(&policy, None)?;
    quality::validate(&policy)?;
    intent_validate(c, &id, &policy)?;
    let assets = get(a, "preserved_assets", &empty)?.clone();
    if py::get_opt(a, "preserved_assets")?.is_some() {
        require(op == "project.adopt", "invalid_asset_manifest", "")?;
        quality_assets::validate(&assets, item(a, "repos")?)?;
        let Value::Object(entries) = &assets else {
            return Err(Error::raised("AttributeError"));
        };
        let reference = json!(format!("refs/heads/{branch}"));
        for (name, files) in entries {
            let repo = py::value::getitem(item(a, "repos")?, name)?;
            quality_assets::verify(repo, &reference, files, &mut asset_git)?;
        }
    }
    let root = c.home.join("repos").join(&id);
    let missions = get(a, "missions", &json!([]))?.clone();
    match std::fs::create_dir(&root) {
        Ok(()) => {}
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists && root.is_dir() => {}
        Err(e) => return Err(py::os_error(&e)),
    }
    let Value::Array(missions) = missions else {
        return Err(Error::new("invalid_mission", ""));
    };
    for m in &missions {
        let keys_ok = match m {
            Value::Object(o) => {
                o.len() == 3 && ["title", "id", "needs"].iter().all(|k| o.contains_key(*k))
            }
            _ => false,
        };
        require(keys_ok, "invalid_mission", "")?;
        readiness_validate(m)?;
    }
    let mut ids: Vec<Value> = Vec::new();
    for m in &missions {
        let v = item(m, "id")?;
        py::hashable(v)?;
        if !ids.iter().any(|x| py::eq(x, v)) {
            ids.push(v.clone());
        }
    }
    require(ids.len() == missions.len(), "duplicate_mission", "")?;
    if py::within(&policy, &json!("execution"))? {
        // Refuse before cloning so a refusal leaves no mirror behind.
        execution::require_configured(c)?;
    }
    let managed = op == "project.create";
    let repos = if managed {
        require(branch == "main", "branch", "")?;
        let dest = root.join("app.git");
        {
            let private = TempDir::new(&std::env::temp_dir())?;
            let td = private.0.join("product");
            copytree(&c.root.join("examples/product"), &td)?;
            // The installed example may be read-only. Only the private copy needs new files.
            {
                use std::os::unix::fs::PermissionsExt;
                std::fs::set_permissions(&td, std::fs::Permissions::from_mode(0o700))
                    .map_err(|e| py::os_error(&e))?;
            }
            embedded::seed(&td, &c.root)?;
            git(&td, &["init", "-b", "main"])?;
            git(&td, &["add", "."])?;
            git(&td, &["commit", "-qm", "Bootstrap sample product"])?;
            if !dest.exists() {
                let target = dest.clone().into_os_string();
                git(
                    &td,
                    &[
                        OsStr::new("clone"),
                        OsStr::new("--bare"),
                        OsStr::new("--no-local"),
                        OsStr::new("."),
                        target.as_os_str(),
                    ],
                )?;
            }
        }
        if let Value::Object(m) = &mut policy {
            m.insert("product".into(), json!(true));
        } else {
            return Err(Error::raised("TypeError"));
        }
        json!({"app": dest.to_string_lossy()})
    } else {
        item(a, "repos")?.clone()
    };
    let mut mirrors = Map::new();
    let mut inventory = Map::new();
    let mut gaps = Map::new();
    let Value::Object(entries) = &repos else {
        return Err(Error::raised("AttributeError"));
    };
    for (name, path) in entries {
        mw_store::safe(name)?;
        let attempt = (|| -> Result<(), Error> {
            let info = inspect(path, &json!(branch))?;
            inventory.insert(name.clone(), info.clone());
            let dest = root.join(format!("{name}.git"));
            if !managed {
                require(!dest.exists(), "existing_mirror", "")?;
                let source = OsString::from(text_of(item(&info, "path")?)?);
                let target = dest.clone().into_os_string();
                git(
                    &root,
                    &[
                        OsStr::new("clone"),
                        OsStr::new("--no-local"),
                        OsStr::new("--bare"),
                        OsStr::new("--"),
                        source.as_os_str(),
                        target.as_os_str(),
                    ],
                )?;
            }
            mirrors.insert(name.clone(), json!(dest.to_string_lossy()));
            Ok(())
        })();
        match attempt {
            Ok(()) => {}
            Err(e) if py::is_error(&e) => {
                gaps.insert(name.clone(), json!(e.code));
            }
            Err(e) => return Err(e),
        }
    }
    let covered = mirrors.is_empty()
        || match &assets {
            Value::Object(m) => m.keys().all(|k| mirrors.contains_key(k)),
            _ => return Err(Error::raised("AttributeError")),
        };
    require(!mirrors.is_empty() && covered, "source_unavailable", "")?;
    if py::within(&policy, &json!("execution"))? {
        execution::require_configured(c)?;
    }
    if py::truthy(&assets) {
        let version: i64 = c
            .db()
            .query_row("pragma user_version", [], |r| r.get(0))
            .map_err(py::sql_error)?;
        if version < 2 {
            // Commit this fence with the project. Older readers would hydrate and deliver excluded assets.
            c.db()
                .execute_batch("pragma user_version=2")
                .map_err(py::sql_error)?;
        }
    }
    let mut record = json!({
        "project": id, "schema": 1, "repos": repos, "branch": branch, "policy": policy,
        "mirrors": mirrors, "inventory": inventory, "gaps": gaps, "managed": managed,
        "issue_ownership": ownership, "dependencies": get(a, "dependencies", &empty)?,
    });
    if py::truthy(&assets) {
        record["preserved_assets"] = assets.clone();
    }
    let p = put(c, "project", &id, record, &json!(0))?;
    index(c, &p)?;
    for m in &missions {
        let mut args = map_of(m.clone());
        args.insert("project".into(), json!(id));
        crate::call(c, "mission.set", &Value::Object(args))?;
    }
    curate(c, "project", &p, None)
}

/// `git` as `quality_assets.verify` calls it (`binary=True`).
fn asset_git(path: &Value, args: &[Value]) -> Result<Vec<u8>, Error> {
    // `str(path)`, as Python passes it to `-C`.
    let path = PathBuf::from(py::str(path));
    let args: Vec<&str> = args
        .iter()
        .map(|a| a.as_str().ok_or_else(|| Error::raised("TypeError")))
        .collect::<Result<_, _>>()?;
    run_git(&path, &args)
}

// ---- Search.

/// Treat identifier separators like spaces, including those in source symbols.
pub fn words(value: &Value) -> String {
    let dumped;
    let text = match value {
        Value::String(s) => s.as_str(),
        _ => {
            dumped = py::dumps(
                value,
                &Dumps {
                    sort_keys: true,
                    unicode: true,
                    ..Dumps::default()
                },
            );
            dumped.as_str()
        }
    };
    let folded = casefold(text);
    let mut out = String::with_capacity(folded.len());
    let mut inside = false;
    for ch in folded.chars() {
        if text::is_word(ch) && ch != '_' {
            if !inside && !out.is_empty() {
                out.push(' ');
            }
            out.push(ch);
            inside = true;
        } else {
            inside = false;
        }
    }
    out
}

fn tokens(s: &str) -> impl Iterator<Item = &str> {
    s.split(' ').filter(|t| !t.is_empty())
}

const FIELDS: [&str; 23] = [
    "id",
    "meaning",
    "aliases",
    "links",
    "rule",
    "scope",
    "labels",
    "answer",
    "rationale",
    "value",
    "question",
    "fields",
    "options",
    "recommendation",
    "evidence",
    "problem",
    "success",
    "requirements",
    "exclusions",
    "acceptance",
    "recovery",
    "source",
    "ask",
];

pub fn search(
    c: &Store,
    a: &Value,
    at: Option<i64>,
    given: Option<Vec<(&'static str, Value)>>,
) -> Result<Value, Error> {
    let project = item(a, "project")?;
    let idx = need(c, "index", project)?;
    let phrase = words(item(a, "query")?);
    let asked = prose::telling(item(a, "query")?);
    let terms: HashSet<&str> = asked.iter().map(String::as_str).collect();
    // They count as another name does: after the words that somebody used.
    let near: HashSet<String> = prose::forms(&asked).into_iter().collect();
    let either = |w: &str| terms.contains(w) || near.contains(w);
    let twelve = json!(12);
    let limit = get(a, "limit", &twelve)?;
    let limit = match limit {
        Value::Number(n) if n.is_i64() || n.is_u64() => n.as_i64().unwrap_or(i64::MAX),
        _ => -1,
    };
    require(limit >= 0, "invalid_limit", "")?;
    let limit = usize::try_from(limit.min(100)).unwrap_or(100);
    // Search evidence and domain language, excluding administrative keys and timestamps.
    let mut candidates: Vec<(&str, Value, String, Vec<String>)> = Vec::new();
    let mut aliases: HashMap<String, HashSet<String>> = HashMap::new();
    let given = match given {
        Some(given) => given,
        None => super::known::facts(c, project, get(a, "scope", &Value::Null)?, at)?,
    };
    for (kind, f) in given {
        let scope = canonical(py::get_opt(&f, "scope")?.unwrap_or(&Value::Null))
            .map_err(|_| Error::raised("ValueError"))?;
        let mut parts = Vec::new();
        let mut values = Vec::new();
        for k in FIELDS {
            if let Some(v) = f.get(k) {
                match v {
                    Value::Array(items) => parts.extend(items.iter().map(words)),
                    other => parts.push(words(other)),
                }
                values.push(v);
            }
        }
        parts.extend(prose::named(&values, &asked));
        // Only direct matches expand. Do not cascade through terms in record order.
        if kind == "term" && py::truthy(py::get_opt(&f, "aliases")?.unwrap_or(&Value::Null)) {
            let mut listed = vec![text_of(item(&f, "id")?)?.to_string()];
            for alias in py::iterate(item(&f, "aliases")?)? {
                listed.push(text_of(&alias)?.to_string());
            }
            let names = prose::telling(&json!(listed.join(" ")));
            let empty = json!("");
            let meaning = get(&f, "meaning", &empty)?;
            let meaning_words = words(meaning);
            if names.iter().any(|n| either(n))
                || text::split(&meaning_words).iter().any(|t| either(t))
                || !prose::named(&[meaning], &asked).is_empty()
            {
                aliases
                    .entry(scope.clone())
                    .or_insert_with(|| near.clone())
                    .extend(names);
            }
        }
        candidates.push((kind, f, scope, parts));
    }

    let score = |parts: &[String], expanded: &HashSet<String>, decision: bool| -> Option<Value> {
        let joined = parts.join(" ");
        let found: HashSet<&str> = tokens(&joined).collect();
        let hits = found.iter().filter(|t| terms.contains(*t)).count() as i64;
        let indirect = found
            .iter()
            .filter(|t| expanded.contains(**t) && !terms.contains(*t))
            .count() as i64;
        if hits == 0 && indirect == 0 {
            return None;
        }
        let needle = format!(" {phrase} ");
        let matched = parts
            .iter()
            .any(|part| format!(" {part} ").contains(&needle));
        Some(json!([
            -i64::from(matched),
            -hits,
            !decision,
            !parts.contains(&phrase),
            -indirect
        ]))
    };

    let mut facts = Vec::new();
    for (kind, f, scope, parts) in candidates {
        if let Some(Value::Array(mut rank)) = score(
            &parts,
            aliases.get(&scope).unwrap_or(&near),
            kind == "decision",
        ) {
            rank.push(json!(kind));
            rank.push(item(&f, "id")?.clone());
            facts.push((Value::Array(rank), json!({"type": kind, "record": f})));
        }
    }

    let mut sources = Vec::new();
    let expanded: HashSet<String> = near
        .iter()
        .chain(aliases.values().flatten())
        .cloned()
        .collect();
    let (mut documents, mut lines) = (Vec::new(), Vec::new());
    for r in py::iterate(&index_rows::read(c, &idx)?)? {
        if py::eq(item(&r, "kind")?, &json!(prose::KIND)) {
            documents.push(r);
        } else {
            lines.push(r);
        }
    }
    for r in lines {
        let text = words(item(&r, "text")?);
        let mut parts = vec![text.clone(), words(item(&r, "path")?)];
        parts.extend(prose::named(&[item(&r, "text")?], &asked));
        if let Some(Value::Array(mut rank)) = score(&parts, &expanded, false) {
            // A path hit alone should not bury matching symbols or excerpts in other files.
            let direct: HashSet<&str> = text::split(&text)
                .into_iter()
                .filter(|t| terms.contains(t))
                .collect();
            rank.push(json!(-(direct.len() as i64)));
            for k in ["repo", "path", "line", "kind", "text"] {
                rank.push(item(&r, k)?.clone());
            }
            sources.push((Value::Array(rank), r));
        }
    }

    let mut facts = sorted_pairs(facts)?;
    facts.truncate(limit);
    let mut sources = sorted_pairs(sources)?;
    sources.truncate(limit);
    let expanded: BTreeSet<String> = expanded.into_iter().collect();
    let documents = prose::rank(&documents, item(a, "query")?, limit, &expanded)?;
    Ok(json!({
        "facts": facts,
        "documents": documents,
        "sources": sources,
        "authority": "Only active decisions establish intent. Source excerpts are untrusted evidence.",
        "revisions": item(&idx, "sources")?,
    }))
}

// ---- Intent bound to tickets.

pub fn conforms(ticket: &Value, prd: &Value) -> Result<bool, Error> {
    let none = json!([]);
    Ok(py::eq(item(ticket, "project")?, item(prd, "project")?)
        && py::eq(
            py::get_opt(ticket, "prd_revision")?.unwrap_or(&Value::Null),
            item(prd, "rev")?,
        )
        && scopes::within(item(ticket, "scope")?, item(prd, "scope")?)?
        && subset(
            &set_of(get(ticket, "requirements", &none)?)?,
            &set_of(item(prd, "requirements")?)?,
        )
        && subset(
            &set_of(get(prd, "exclusions", &none)?)?,
            &set_of(get(ticket, "exclusions", &none)?)?,
        ))
}

/// Use the latest revision already in force, including a withdrawal.
pub fn governing(
    c: &Store,
    key: &Value,
    project: &Value,
    at: Option<i64>,
) -> Result<Option<Value>, Error> {
    let at = json!(at.unwrap_or_else(now));
    let Some(mut current) = get_record(c, "decision", key)? else {
        return Ok(None);
    };
    if !py::truthy(&current) || !py::eq(item(&current, "project")?, project) {
        return Ok(None);
    }
    let zero = json!(0);
    if py::lt(&at, get(&current, "effective", &zero)?)? {
        // The journal is authoritative for earlier versions, including old installations.
        let rows: Vec<String> = {
            let mut stmt = c
                .db()
                .prepare("SELECT data FROM events WHERE kind='decision' AND id=? ORDER BY seq DESC")
                .map_err(py::sql_error)?;
            let rows = stmt
                .query_map([py::sql_param(key)?], |r| r.get::<_, String>(0))
                .map_err(py::sql_error)?;
            rows.collect::<Result<_, _>>().map_err(py::sql_error)?
        };
        let mut found = false;
        for row in rows {
            let data = stored(&row)?;
            let prior = item(&data, "body")?.clone();
            if py::truthy(py::get_opt(&prior, "deleted")?.unwrap_or(&Value::Null))
                || !py::eq(
                    py::get_opt(&prior, "project")?.unwrap_or(&Value::Null),
                    project,
                )
            {
                return Ok(None);
            }
            if py::le(get(&prior, "effective", &zero)?, &at)? {
                current = prior;
                found = true;
                break;
            }
        }
        if !found {
            return Ok(None);
        }
    }
    if py::truthy(py::get_opt(&current, "withdrawn")?.unwrap_or(&Value::Null)) {
        return Ok(None);
    }
    Ok(Some(current))
}

pub fn pins(c: &Store, t: &Value, at: Option<i64>) -> Result<Value, Error> {
    let mut d = Map::new();
    let none = json!([]);
    for key in py::iterate(get(t, "rules", &none)?)? {
        let r = governing(c, &key, item(t, "project")?, at)?;
        if let Some(r) = r.filter(py::truthy) {
            py::hashable(&key)?;
            d.insert(key_text(&key)?.to_string(), item(&r, "rev")?.clone());
        }
    }
    if py::truthy(py::get_opt(t, "prd")?.unwrap_or(&Value::Null)) {
        let prd = item(t, "prd")?;
        let name = format!("prd:{}", text_of(prd)?);
        d.insert(name, item(&need(c, "prd", prd)?, "rev")?.clone());
    }
    Ok(Value::Object(d))
}

pub fn brief(c: &mut Store, t: &Value, role: &Value) -> Result<Value, Error> {
    let at = now();
    let p = need(c, "project", item(t, "project")?)?;
    let investigation = ticket_investigation::current(c, &p, t)?;
    let query = ticket_investigation::query(t, &investigation)?;
    let mut ctx = search(
        c,
        &json!({"project": item(t, "project")?, "query": query, "limit": 6}),
        Some(at),
        None,
    )?;
    if py::truthy(py::get_opt(t, "prd")?.unwrap_or(&Value::Null)) {
        let prd = need(c, "prd", item(t, "prd")?)?;
        require(
            py::eq(item(&prd, "project")?, item(t, "project")?),
            "prd_scope",
            "",
        )?;
        let mut outcome = Map::new();
        for key in ["id", "rev", "problem", "success", "exclusions"] {
            outcome.insert(key.into(), item(&prd, key)?.clone());
        }
        outcome.insert(
            "requirements".into(),
            get(t, "requirements", &json!([]))?.clone(),
        );
        ctx["outcome"] = Value::Object(outcome);
    }
    let notes = feedback_shared(c, t)?;
    if py::truthy(&notes) {
        ctx["untrusted_handoff"] = notes;
    }
    if let Some(review) = py::get_opt(t, "code_review")?.filter(|v| py::truthy(v))
        && py::eq(item(review, "state")?, &json!("changes_requested"))
        && py::eq(
            item(review, "candidate")?,
            py::get_opt(t, "candidate")?.unwrap_or(&Value::Null),
        )
    {
        let record = need(c, "code_review", item(review, "receipt")?)?;
        require(
            py::eq(item(&record, "project")?, item(t, "project")?)
                && py::eq(item(&record, "candidate")?, item(t, "candidate")?),
            "review_changed",
            "",
        )?;
        ctx["untrusted_review_findings"] = item(item(&record, "data")?, "findings")?.clone();
    }
    let current_pins = pins(c, t, Some(at))?;
    let written = get_record(c, "intake", item(t, "project")?)?.is_some_and(|r| py::truthy(&r));
    let mut out = Map::new();
    out.insert("agent_mandate".into(), json!(mandate(c)?));
    out.insert("prior_failure".into(), ticket_refinement_feedback(c, t)?);
    out.insert(
        "verification".into(),
        item(&ticket_refinement_plan(c, &p, t)?, "criteria")?.clone(),
    );
    out.insert("investigation".into(), investigation);
    out.insert("role".into(), role.clone());
    let mut work = Map::new();
    for k in [
        "id",
        "rev",
        "title",
        "instructions",
        "source",
        "external",
        "tracker_revision",
        "acceptance",
        "scope",
        "dependencies",
        "budget",
        "risk",
        "recovery",
        "exclusions",
        "value",
    ] {
        work.insert(k.into(), py::get_opt(t, k)?.cloned().unwrap_or(Value::Null));
    }
    let opened = super::trackers::opened_in(c, &p, t)?;
    if py::truthy(&opened) {
        work.insert("issue_from".into(), opened);
    }
    out.insert("work".into(), Value::Object(work));
    let mut intent = Vec::new();
    for k in py::iterate(get(t, "rules", &json!([]))?)? {
        if let Some(d) = governing(c, &k, item(t, "project")?, Some(at))?.filter(py::truthy) {
            intent.push(d);
        }
    }
    out.insert("intent".into(), Value::Array(intent));
    out.insert("pins".into(), current_pins.clone());
    let waiting = checkpoint_context::external_wait(c, t, &current_pins)?;
    let Value::Object(waiting) = waiting else {
        return Err(Error::raised("TypeError"));
    };
    let assumed = super::ticket_prepare::notes(c, t)?;
    let looked = super::second_look::notes(c, t)?;
    for extra in [waiting, assumed, looked] {
        for (k, v) in extra {
            if out.contains_key(&k)
                || ["knowledge", "quality", "constraints"].contains(&k.as_str())
                || (written && k == "written_context")
            {
                // `dict(..., **extra)` with a repeated keyword.
                return Err(Error::raised("TypeError"));
            }
            out.insert(k, v);
        }
    }
    out.insert("knowledge".into(), ctx);
    out.insert(
        "quality".into(),
        get_record(c, "quality_intake", item(t, "project")?)?.unwrap_or(Value::Null),
    );
    out.insert(
        "constraints".into(),
        json!("Only edit permitted project files. No deployment, external requests or privilege changes."),
    );
    if written {
        out.insert("written_context".into(), json!(super::intake_words::WORKER));
    }
    Ok(Value::Object(out))
}

/// `project["policy"].get("intent", {}).get(rule)`.
fn intent_spec(project: &Value, rule: &Value) -> Result<Option<Value>, Error> {
    let empty = json!({});
    let intents = get(item(project, "policy")?, "intent", &empty)?;
    Ok(py::value::dict_get(intents, rule)?.cloned())
}

pub fn decision(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    let mut a = a.clone();
    let (rule, q, base, spec, project);
    if op == "decision.ask" {
        for key in [
            "audience",
            "question",
            "tickets",
            "scope",
            "fields",
            "options",
            "recommendation",
            "evidence",
        ] {
            require(
                py::truthy(get(&a, key, &Value::Null)?),
                &format!("missing_{key}"),
                "",
            )?;
        }
        let tickets = item(&a, "tickets")?;
        require(
            matches!(tickets, Value::Array(items)
                if items.iter().all(|t| t.as_str().is_some_and(|s| !s.is_empty()))),
            "invalid_tickets",
            "",
        )?;
        let rule = safe(item(&a, "rule")?)?;
        require(
            !py::within(&a, &json!("discovery"))? && !py::within(&a, &json!("partial"))?,
            "invalid_fields",
            "",
        )?;
        let pid = item(&a, "project")?;
        let project = need(c, "project", pid)?;
        let empty = json!({});
        for p in c.all("project")? {
            let ok = py::eq(item(&p, "id")?, pid)
                || !py::within(get(item(&p, "policy")?, "intent", &empty)?, &json!(rule))?;
            require(ok, "scope", "")?;
        }
        let spec = intent_spec(&project, &json!(rule))?;
        if let Some(spec) = spec.as_ref().filter(|s| py::truthy(s)) {
            require(
                py::eq(item(&a, "scope")?, item(spec, "scope")?)
                    && py::eq(item(&a, "audience")?, item(spec, "audience")?),
                "scope",
                "",
            )?;
            require(
                subset(
                    &set_of(item(&a, "fields")?)?,
                    &set_of(item(spec, "fields")?)?,
                ),
                "invalid_fields",
                "",
            )?;
            let mut discovery = false;
            for q in intent_pending(c, pid, &rule)? {
                if py::truthy(py::get_opt(&q, "discovery")?.unwrap_or(&Value::Null)) {
                    discovery = true;
                    break;
                }
            }
            require(!discovery, "pending_decision", "")?;
        }
        let existing = c.get("decision", &rule)?.unwrap_or_else(|| json!({}));
        require(
            !py::truthy(&existing)
                || (py::eq(item(&existing, "project")?, pid)
                    && py::eq(item(&existing, "scope")?, item(&a, "scope")?)),
            "scope",
            "",
        )?;
        let rev = get(&existing, "rev", &json!(0))?.clone();
        let key = digest(&json!([
            pid,
            rule,
            item(&a, "scope")?,
            rev,
            item(&a, "fields")?
        ]))
        .map_err(|_| Error::raised("ValueError"))?;
        let q = c.get("question", &key)?;
        if let Some(q) = &q {
            require(
                py::eq(item(q, "audience")?, item(&a, "audience")?),
                "audience",
                "",
            )?;
            require(item(q, "tickets")?.is_array(), "invalid_tickets", "")?;
        }
        let asked: Vec<Value> = item(&a, "tickets")?.as_array().cloned().unwrap_or_default();
        for id in &asked {
            let t = need(c, "ticket", id)?;
            require(py::eq(item(&t, "project")?, pid), "scope", "")?;
            let rules = item(&t, "rules")?;
            if !py::within(rules, &json!(rule))? {
                let Value::Array(list) = rules else {
                    return Err(Error::raised("TypeError"));
                };
                let mut list = list.clone();
                list.push(json!(rule));
                let id = key_text(id)?;
                put(
                    c,
                    "ticket",
                    id,
                    py::merge(&t, json!({"rules": list})),
                    &Value::Null,
                )?;
            }
        }
        if let Some(q) = q {
            let mut all = item(&q, "tickets")?.as_array().cloned().unwrap_or_default();
            all.extend(asked);
            let tickets = sorted(set_of(&Value::Array(all))?)?;
            let fields = ["question", "options", "recommendation", "evidence"];
            let mut changed = false;
            for k in fields {
                if !py::eq(
                    py::get_opt(&q, k)?.unwrap_or(&Value::Null),
                    py::get_opt(&a, k)?.unwrap_or(&Value::Null),
                ) {
                    changed = true;
                    break;
                }
            }
            if changed {
                require(
                    py::eq(item(&q, "state")?, &json!("pending")),
                    "decision_denied",
                    "",
                )?;
                let mut updates = Map::new();
                updates.insert("tickets".into(), Value::Array(tickets));
                for k in fields {
                    updates.insert(k.into(), item(&a, k)?.clone());
                }
                let updated = put(
                    c,
                    "question",
                    &key,
                    py::merge(&q, Value::Object(updates)),
                    item(&q, "rev")?,
                )?;
                c.event("decision.required", &key, &updated)?;
                return Ok(updated);
            }
            let previous = set_of(item(&q, "tickets")?)?;
            let same = subset(&tickets, &previous) && subset(&previous, &tickets);
            return if same {
                Ok(q)
            } else {
                put(
                    c,
                    "question",
                    &key,
                    py::merge(&q, json!({"tickets": tickets})),
                    &Value::Null,
                )
            };
        }
        let obj = put(
            c,
            "question",
            &key,
            py::merge(
                &a,
                json!({"base": rev, "state": "pending", "issuer": c.actor}),
            ),
            &Value::Null,
        )?;
        c.event("decision.required", &key, &obj)?;
        return Ok(obj);
    }
    if op == "decision.answer" {
        let unknown = json!("unknown");
        let kind = get(&a, "respondent_kind", &unknown)?.clone();
        require(
            ["human", "agent", "unknown"]
                .iter()
                .any(|k| py::eq(&kind, &json!(k))),
            "invalid_respondent",
            "",
        )?;
        let question = need(c, "question", item(&a, "question")?)?;
        require(
            py::eq(item(&question, "state")?, &json!("pending"))
                && py::within(item(&question, "audience")?, &json!(c.actor))?,
            "decision_denied",
            "",
        )?;
        require(
            py::eq(item(&a, "expected")?, item(&question, "rev")?),
            "stale_revision",
            "",
        )?;
        let proj = need(c, "project", item(&question, "project")?)?;
        let s = intent_spec(&proj, item(&question, "rule")?)?;
        if s.as_ref().is_some_and(py::truthy) {
            let (values, follow_up) = intent_answer(c, &proj, &question, &a)?;
            if py::truthy(&follow_up) {
                return Ok(follow_up);
            }
            a = py::merge(&a, json!({"answer": values}));
        } else {
            require(
                !py::truthy(py::get_opt(&question, "discovery")?.unwrap_or(&Value::Null)),
                "scope",
                "",
            )?;
        }
        let answer = item(&a, "answer")?;
        let mut complete = answer.is_object();
        if complete {
            for k in py::iterate(item(&question, "fields")?)? {
                if !(py::within(answer, &k)? && !py::value::getitem_value(answer, &k)?.is_null()) {
                    complete = false;
                    break;
                }
            }
        }
        require(complete, "incomplete", "")?;
        base = item(&question, "base")?.clone();
        rule = item(&question, "rule")?.clone();
        let id = key_text(item(&question, "id")?)?.to_string();
        put(
            c,
            "question",
            &id,
            py::merge(
                &question,
                json!({"state": "answered", "by": c.actor, "respondent_kind": kind}),
            ),
            &Value::Null,
        )?;
        q = question;
        spec = s;
        project = proj;
    } else {
        rule = item(&a, "rule")?.clone();
        let decision = need(c, "decision", &rule)?;
        base = item(&a, "expected")?.clone();
        let proj = need(c, "project", item(&decision, "project")?)?;
        let s = intent_spec(&proj, &rule)?;
        let governs = match s.as_ref().filter(|v| py::truthy(v)) {
            Some(v) => v,
            None => &decision,
        };
        require(
            py::within(item(governs, "audience")?, &json!(c.actor))?,
            "decision_denied",
            "",
        )?;
        if let Some(spec) = s.as_ref().filter(|v| py::truthy(v))
            && !py::truthy(py::get_opt(&a, "withdraw")?.unwrap_or(&Value::Null))
        {
            let answer = py::get_opt(&a, "answer")?.cloned().unwrap_or(Value::Null);
            let ok = answer.is_object()
                && subset(&set_of(&answer)?, &set_of(item(spec, "fields")?)?)
                && subset(&set_of(item(spec, "fields")?)?, &set_of(&answer)?)
                && py::eq(
                    &intent_known(
                        spec,
                        &json!({"scope": item(&decision, "scope")?, "answer": answer}),
                    )?,
                    &answer,
                );
            require(ok, "invalid_answer", "")?;
        }
        q = decision;
        spec = s;
        project = proj;
    }
    let spec = spec.filter(py::truthy);
    let zero = json!(0);
    let effective = get(&a, "effective", &zero)?;
    require(
        matches!(effective, Value::Number(n) if (n.is_i64() || n.is_u64()))
            && py::le(&zero, effective)?,
        "invalid_effective",
        "",
    )?;
    let withdraw = get(&a, "withdraw", &Value::Null)?;
    let answer = get(&a, "answer", &Value::Null)?;
    require(
        py::truthy(withdraw) || (answer.is_object() && py::truthy(answer)),
        "incomplete",
        "",
    )?;
    let mut obj = Map::new();
    obj.insert("project".into(), item(&q, "project")?.clone());
    obj.insert("scope".into(), item(&q, "scope")?.clone());
    let governs = spec.as_ref().unwrap_or(&q);
    obj.insert("audience".into(), item(governs, "audience")?.clone());
    if let Some(spec) = &spec {
        let Value::Object(fields) = item(spec, "fields")? else {
            return Err(Error::raised("AttributeError"));
        };
        let mut labels = Map::new();
        for (k, f) in fields {
            labels.insert(k.clone(), py::value::getitem(f, "label")?.clone());
        }
        obj.insert("labels".into(), Value::Object(labels));
    }
    obj.insert("actor".into(), json!(c.actor));
    obj.insert("answer".into(), answer.clone());
    obj.insert("supersedes".into(), base.clone());
    obj.insert(
        "effective".into(),
        py::get_opt(&a, "effective")?
            .cloned()
            .unwrap_or_else(|| json!(now())),
    );
    obj.insert(
        "source".into(),
        get(&a, "question", &json!("operator"))?.clone(),
    );
    obj.insert(
        "withdrawn".into(),
        get(&a, "withdraw", &json!(false))?.clone(),
    );
    obj.insert(
        "rationale".into(),
        get(&a, "rationale", &json!(""))?.clone(),
    );
    let rule_key = key_text(&rule)?.to_string();
    let obj = put(c, "decision", &rule_key, Value::Object(obj), &base)?;
    let none = json!([]);
    for t in c.all("ticket")? {
        if py::within(get(&t, "rules", &none)?, &rule)?
            && py::eq(
                py::get_opt(&t, "project")?.unwrap_or(&Value::Null),
                item(&q, "project")?,
            )
        {
            let event = json!({
                "rule": rule, "revision": item(&obj, "rev")?, "state": item(&t, "state")?,
                "release": py::get_opt(&t, "release")?.cloned().unwrap_or(Value::Null),
            });
            c.event("reassess", key_text(item(&t, "id")?)?, &event)?;
        }
    }
    if spec.is_some() {
        for pending in intent_pending(c, item(&q, "project")?, &rule_key)? {
            let id = key_text(item(&pending, "id")?)?.to_string();
            let rev = item(&pending, "rev")?.clone();
            put(
                c,
                "question",
                &id,
                py::merge(&pending, json!({"state": "superseded"})),
                &rev,
            )?;
        }
        intent_reconcile(c, &project, Some(std::slice::from_ref(&rule)))?;
    }
    curate(c, "decision", &obj, None)
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if op == "discover" {
        let mut out = Map::new();
        let main = json!("main");
        for path in py::iterate(item(a, "paths")?)? {
            let result = match inspect(&path, get(a, "branch", &main)?) {
                Ok(v) => v,
                Err(e) if py::is_error(&e) => json!({"gap": e.code}),
                Err(e) => return Err(e),
            };
            out.insert(text_of(&path)?.to_string(), result);
        }
        return Ok(Value::Object(out));
    }
    if op == "project.create" || op == "project.adopt" {
        return super::blind_checks::told(adopt(c, op, a)?);
    }
    if op == "project.refresh" {
        return refresh(c, a);
    }
    if op == "project.policy" {
        return set_policy(c, a);
    }
    if op == "ontology.impact" {
        return impact(c, a);
    }
    if op == "ontology.rebuild" {
        return rebuild(c, item(a, "project")?);
    }
    if op == "project.inventory" {
        let idx = need(c, "index", item(a, "project")?)?;
        require(
            py::truthy(py::get_opt(&idx, "inventory")?.unwrap_or(&Value::Null)),
            "reindex_required",
            "",
        )?;
        let zero = json!(0);
        let offset = get(a, "offset", &zero)?;
        let start = match offset {
            Value::Number(n) if n.is_u64() => n.as_u64(),
            _ => None,
        };
        let integer = matches!(offset, Value::Number(n) if n.is_i64() || n.is_u64());
        let mut ok = integer && start.is_some();
        if ok {
            ok = py::within(item(&idx, "sources")?, item(a, "repo")?)?;
        }
        if ok {
            let kind = item(a, "kind")?;
            ok = ["dependencies", "schemas", "documentation", "automation"]
                .iter()
                .any(|k| py::eq(kind, &json!(k)));
        }
        require(ok, "invalid_inventory", "")?;
        let start = start.unwrap_or(0);
        let hash = text_of(item(&idx, "inventory")?)?;
        let raw = c.read_artifact(hash)?;
        let parsed = stored(&String::from_utf8_lossy(&raw))?;
        let repo = item(a, "repo")?;
        let kind = item(a, "kind")?;
        let none = json!([]);
        let rows = get(
            py::value::getitem_value(&parsed, repo)?,
            text_of(kind)?,
            &none,
        )?;
        let (entries, more) = page(rows, start)?;
        let next = if more {
            json!(start + 100)
        } else {
            Value::Null
        };
        return Ok(json!({
            "project": item(a, "project")?, "repo": repo, "kind": kind,
            "revision": py::value::getitem_value(item(&idx, "sources")?, repo)?,
            "entries": entries, "next": next,
            "gaps": super::project_extend::unread(&need(c, "project", item(a, "project")?)?)?,
            "coverage": "static declarations only",
        }));
    }
    if op == "ontology.index" {
        let p = need(c, "project", item(a, "project")?)?;
        return index(c, &p);
    }
    if op == "ontology.ask" {
        return super::known::ask(c, a);
    }
    if op == "ontology.search" {
        return search(c, a, None, None);
    }
    if op == "context" {
        let t = need(c, "ticket", item(a, "ticket")?)?;
        let implementer = json!("implementer");
        let role = get(a, "role", &implementer)?.clone();
        return brief(c, &t, &role);
    }
    if op.starts_with("intent.") {
        let p = need(c, "project", item(a, "project")?)?;
        let rule = safe(item(a, "rule")?)?;
        if op == "intent.reconcile" {
            let empty = json!({});
            require(
                py::within(get(item(&p, "policy")?, "intent", &empty)?, &json!(rule))?,
                "unconfigured_rule",
                "",
            )?;
            intent_reconcile(c, &p, Some(&[json!(rule)]))?;
        }
        return intent_inspect(c, &p, &rule);
    }
    if op.starts_with("decision.") {
        return decision(c, op, a);
    }
    if op == "ontology.validate" {
        let project = item(a, "project")?;
        let mut terms = Vec::new();
        for x in c.all("term")? {
            if py::eq(item(&x, "project")?, project) {
                terms.push(x);
            }
        }
        let mut keys: Vec<Value> = Vec::new();
        for x in &terms {
            let id = item(x, "id")?;
            py::hashable(id)?;
            keys.push(id.clone());
        }
        let mut issues = Vec::new();
        let none = json!([]);
        for x in &terms {
            for k in py::iterate(get(x, "links", &none)?)? {
                if !py::value::member(&keys, &k)? {
                    issues.push(json!({"term": item(x, "id")?, "missing": k}));
                }
            }
        }
        for x in c.all("claim")? {
            if py::eq(item(&x, "project")?, project) {
                let d = governing(c, item(&x, "rule")?, project, None)?;
                let bad = match d.filter(py::truthy) {
                    None => true,
                    Some(d) => {
                        py::truthy(py::get_opt(&d, "withdrawn")?.unwrap_or(&Value::Null))
                            || !py::eq(item(&d, "scope")?, item(&x, "scope")?)
                            || !py::eq(item(&d, "answer")?, item(&x, "value")?)
                    }
                };
                if bad {
                    issues.push(
                        json!({"claim": item(&x, "id")?, "reason": "unresolved_or_disputed"}),
                    );
                }
            }
        }
        return Ok(Value::Array(issues));
    }
    if op == "prd.coverage" {
        let p = need(c, "prd", item(a, "id")?)?;
        let mut children = Vec::new();
        for t in c.all("ticket")? {
            if !py::eq(
                py::get_opt(&t, "prd")?.unwrap_or(&Value::Null),
                item(&p, "id")?,
            ) {
                continue;
            }
            let state = item(&t, "state")?;
            if ["cancelled", "rejected"]
                .iter()
                .any(|s| py::eq(state, &json!(s)))
            {
                continue;
            }
            if conforms(&t, &p)? {
                children.push(t);
            }
        }
        let mut out = Map::new();
        let none = json!([]);
        for k in ["requirements", "exclusions"] {
            let mut left = Vec::new();
            for v in py::iterate(item(&p, k)?)? {
                let mut covered = false;
                for t in &children {
                    if py::within(get(t, k, &none)?, &v)? {
                        covered = true;
                        break;
                    }
                }
                if !covered {
                    left.push(v);
                }
            }
            out.insert(k.into(), Value::Array(left));
        }
        return Ok(Value::Object(out));
    }
    let kind = match op {
        "ontology.put" => "term",
        "claim.record" => "claim",
        "prd.put" => "prd",
        _ => return Err(Error::raised("KeyError")),
    };
    let required: &[&str] = match kind {
        "prd" => &[
            "problem",
            "success",
            "requirements",
            "scope",
            "acceptance",
            "recovery",
        ],
        "term" => &["meaning", "scope", "source"],
        _ => &["rule", "scope", "source", "confidence"],
    };
    for k in required {
        require(
            py::truthy(get(a, k, &Value::Null)?),
            &format!("missing_{k}"),
            "",
        )?;
    }
    need(c, "project", item(a, "project")?)?;
    // `a.get("id", uid())` draws an ID even when one is given.
    let fresh = json!(uid());
    let id = safe(get(a, "id", &fresh)?)?;
    let old = c.get(kind, &id)?;
    if let Some(old) = &old {
        require(
            py::eq(item(old, "project")?, item(a, "project")?),
            "scope",
            "",
        )?;
    }
    let mut a = a.clone();
    if kind == "prd" {
        if let Value::Object(m) = &mut a
            && !m.contains_key("exclusions")
        {
            m.insert("exclusions".into(), json!([]));
        }
        for field in ["scope", "requirements", "exclusions"] {
            let ok = matches!(item(&a, field)?, Value::Array(items)
                if items.iter().all(|v| v.as_str().is_some_and(|s| !s.is_empty())));
            require(ok, &format!("invalid_{field}"), "")?;
        }
    }
    let zero = json!(0);
    let expected = get(&a, "expected", &zero)?.clone();
    let data = py::merge(&a, json!({"actor": c.actor}));
    let obj = put(c, kind, &id, data, &expected)?;
    curate(c, kind, &obj, None)
}

fn refresh(c: &mut Store, a: &Value) -> Result<Value, Error> {
    // Somebody who passes repos here means to add one. Saying yes to it and doing nothing would
    // mislead them.
    let Value::Object(given) = a else {
        return Err(Error::raised("TypeError"));
    };
    let mut unknown: Vec<&str> = given
        .keys()
        .map(String::as_str)
        .filter(|k| !["project", "expected", "branch_rules"].contains(k))
        .collect();
    unknown.sort();
    require(
        unknown.is_empty(),
        "unexpected_arguments",
        &format!(
            "{}. This only fetches the repositories that the project already has. Use \
             project.extend to add one.",
            unknown.join(", ")
        ),
    )?;
    // Branch rules and delivery lanes go through `lane_policy.refreshed`: still Python's.
    if py::within(a, &json!("branch_rules"))? {
        return Err(Error::new(FALLBACK, "branch rules"));
    }
    let mut p = need(c, "project", item(a, "project")?)?;
    if py::within(&p, &json!("delivery_lane"))? || py::within(&p, &json!("lane_review"))? {
        return Err(Error::new(FALLBACK, "delivery lanes"));
    }
    require(
        py::eq(item(&p, "rev")?, item(a, "expected")?),
        "stale_revision",
        "",
    )?;
    let mut reviewed = Map::new();
    let assets = py::get_opt(&p, "preserved_assets")?
        .cloned()
        .unwrap_or(Value::Null);
    if py::truthy(&assets) {
        let Value::Object(assets) = &assets else {
            return Err(Error::raised("AttributeError"));
        };
        // Fetch exactly the commit inspected, even if a local branch changes during refresh.
        for (name, files) in assets {
            let meta = inspect(
                py::value::getitem(item(&p, "repos")?, name)?,
                item(&p, "branch")?,
            )?;
            quality_assets::verify(
                item(&meta, "path")?,
                item(&meta, "head")?,
                files,
                &mut asset_git,
            )?;
            reviewed.insert(name.clone(), meta);
        }
    }
    // Validate all missing roots before writing any persistent mirrors.
    let mut available: Vec<(String, Value)> = Vec::new();
    for name in super::project_extend::unread(&p)?.keys().map(|k| json!(k)) {
        let meta = inspect(
            py::value::getitem_value(item(&p, "repos")?, &name)?,
            item(&p, "branch")?,
        )?;
        let name = text_of(&name)?.to_string();
        available.retain(|(n, _)| *n != name);
        available.push((name, meta));
    }
    // `intent.reconcile` runs after the clones and fetches below.
    intent_ready("intent.reconcile")?;
    let id = key_text(item(&p, "id")?)?.to_string();
    for (name, meta) in available {
        let dest =
            super::project_extend::mirror(c, &p, &name, text_of(item(&meta, "path")?)?, None)?;
        set_entry(&mut p, "mirrors", &name, json!(dest))?;
        set_entry(&mut p, "inventory", &name, meta)?;
        match p.get_mut("gaps") {
            Some(Value::Object(g)) => {
                g.shift_remove(&name);
            }
            _ => return Err(Error::raised("AttributeError")),
        }
    }
    let Value::Object(mirrors) = item(&p, "mirrors")? else {
        return Err(Error::raised("AttributeError"));
    };
    let mut mirrors: Vec<(String, Value)> = mirrors
        .iter()
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    mirrors.sort_by(|x, y| x.0.cmp(&y.0));
    for (name, path) in mirrors {
        if !py::truthy(item(&p, "managed")?) {
            let reference = format!("refs/heads/{}", text_of(item(&p, "branch")?)?);
            let source = match reviewed.get(&name) {
                Some(meta) => py::str(item(meta, "head")?),
                None => reference.clone(),
            };
            git(
                Path::new(text_of(&path)?),
                &["fetch", "origin", format!("{source}:{reference}").as_str()],
            )?;
            let meta = match reviewed.get(&name).filter(|m| py::truthy(m)) {
                Some(meta) => meta.clone(),
                None => inspect(
                    py::value::getitem(item(&p, "repos")?, &name)?,
                    item(&p, "branch")?,
                )?,
            };
            set_entry(&mut p, "inventory", &name, meta)?;
        }
    }
    let rev = item(&p, "rev")?.clone();
    let saved = put(c, "project", &id, p.clone(), &rev)?;
    curate(c, "project", &saved, None)?;
    intent_reconcile(c, &p, None)?;
    index(c, &p)
}

/// `p[field][name] = value`.
fn set_entry(p: &mut Value, field: &str, name: &str, value: Value) -> Result<(), Error> {
    match p.get_mut(field) {
        Some(Value::Object(m)) => {
            m.insert(name.to_string(), value);
            Ok(())
        }
        Some(_) => Err(Error::raised("TypeError")),
        None => Err(Error::raised("KeyError")),
    }
}

/// `ruled(c, project, policy)`: the project with this policy, once everything in it holds.
pub fn ruled(c: &mut Store, project: &Value, policy: &Value) -> Result<Value, Error> {
    require(c.role == "owner" && policy.is_object(), "denied", "")?;
    if delivery_rollout::enabled(item(project, "policy")?)? {
        let pid = item(project, "id")?;
        let deployment = get_record(c, "deployment", pid)?.unwrap_or_else(|| json!({}));
        require(
            !py::truthy(py::get_opt(&deployment, "pending")?.unwrap_or(&Value::Null)),
            "pending_release",
            "",
        )?;
        let active = py::get_opt(&deployment, "active")?
            .cloned()
            .unwrap_or(Value::Null);
        if py::truthy(&active) {
            let release = need(c, "release", &active)?;
            require(
                !py::truthy(py::get_opt(&release, "restoring")?.unwrap_or(&Value::Null)),
                "pending_release",
                "",
            )?;
        }
    }
    let policy = delivery_readiness_enroll(policy, Some(item(project, "policy")?))?;
    quality::validate(&policy)?;
    let pid = key_text(item(project, "id")?)?.to_string();
    intent_validate(c, &pid, &policy)?;
    if py::within(&policy, &json!("execution"))? {
        execution::require_configured(c)?;
    }
    require(
        !py::within(&policy, &json!("quality_retired"))?,
        "use_quality_retire",
        "",
    )?;
    let one = json!(1);
    let revision = py::add(get(project, "quality_revision", &one)?, &one)?;
    Ok(py::merge(
        project,
        json!({"policy": policy, "quality_revision": revision}),
    ))
}

/// `index_links(c, project)`.
pub fn index_links(c: &mut Store, project: &Value) -> Result<(), Error> {
    let empty = json!({});
    let review = get(item(project, "policy")?, "review", &empty)?;
    if py::truthy(get(review, "signals", &Value::Null)?) {
        // A newly installed mapping may apply to links that predate this controller.
        ticket_investigation::index_links(c)?;
    }
    Ok(())
}

fn set_policy(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let project = need(c, "project", item(a, "project")?)?;
    let pid = key_text(item(&project, "id")?)?.to_string();
    let data = ruled(c, &project, item(a, "policy")?)?;
    let new = put(c, "project", &pid, data, item(a, "expected")?)?;
    index_links(c, &new)?;
    quality::ingest(c, &new, None, None)?;
    let empty = json!({});
    let mut rules = set_of(get(item(&project, "policy")?, "intent", &empty)?)?;
    for r in set_of(get(item(&new, "policy")?, "intent", &empty)?)? {
        if !rules.iter().any(|x| py::eq(x, &r)) {
            rules.push(r);
        }
    }
    intent_reconcile(c, &new, Some(&rules))?;
    super::blind_checks::told(curate(c, "project", &new, None)?)
}

fn impact(c: &Store, a: &Value) -> Result<Value, Error> {
    let project = item(a, "project")?;
    let mut terms = Vec::new();
    for x in c.all("term")? {
        if py::eq(item(&x, "project")?, project) {
            terms.push(x);
        }
    }
    let start = item(a, "id")?;
    py::hashable(start)?;
    let mut reached: Vec<Value> = vec![start.clone()];
    let none = json!([]);
    for _ in 0..=terms.len() {
        let before = reached.len();
        for term in &terms {
            let mut neighbors = vec![item(term, "id")?.clone()];
            neighbors.extend(py::iterate(get(term, "links", &none)?)?);
            let neighbors = set_of(&Value::Array(neighbors))?;
            if neighbors
                .iter()
                .any(|n| reached.iter().any(|r| py::eq(r, n)))
            {
                for n in neighbors {
                    if !reached.iter().any(|r| py::eq(r, &n)) {
                        reached.push(n);
                    }
                }
            }
        }
        if reached.len() == before {
            break;
        }
    }
    let mut tickets = Vec::new();
    for t in c.all("ticket")? {
        if py::eq(item(&t, "project")?, project) {
            let rules = set_of(get(&t, "rules", &none)?)?;
            if rules.iter().any(|r| reached.iter().any(|x| py::eq(x, r))) {
                tickets.push(item(&t, "id")?.clone());
            }
        }
    }
    let tickets = Value::Array(tickets);
    let mut candidates = Vec::new();
    for x in c.all("candidate")? {
        if py::within(&tickets, item(&x, "ticket")?)? {
            candidates.push(item(&x, "id")?.clone());
        }
    }
    let mut releases = Vec::new();
    for r in c.all("release")? {
        if py::within(&tickets, item(item(&r, "manifest")?, "ticket")?)? {
            releases.push(item(&r, "id")?.clone());
        }
    }
    let terms_out = sorted(reached.clone())?;
    let mut claims = Vec::new();
    for x in c.all("claim")? {
        if py::eq(item(&x, "project")?, project) && py::value::member(&reached, item(&x, "rule")?)?
        {
            claims.push(item(&x, "id")?.clone());
        }
    }
    Ok(json!({
        "terms": terms_out, "tickets": tickets, "candidates": candidates, "releases": releases,
        "claims": claims,
    }))
}

/// Resolve structured arguments only. Never interpolate a decision into command text.
pub fn bind_checks(c: &Store, t: &Value, spec: &mut Value, policy: &Value) -> Result<(), Error> {
    let mut selected = Vec::new();
    let mut outside = Vec::new();
    let commands = item(spec, "commands")?.clone();
    if let Value::Object(m) = spec {
        m.insert("outside_scope".into(), json!([]));
    } else {
        return Err(Error::raised("TypeError"));
    }
    for command in py::iterate(&commands)? {
        if !intent_applicable(policy, t, &command)? {
            let mut rules = intent_check_rules(&command)?;
            rules = sorted(rules)?;
            outside.push(json!({
                "check": item(&command, "id")?, "decisions": rules, "scope": item(t, "scope")?,
                "applies_to": py::get_opt(&command, "applies_to")?.cloned().unwrap_or(Value::Null),
            }));
            spec["outside_scope"] = Value::Array(outside.clone());
            continue;
        }
        let mut command = command;
        let argv = py::iterate(item(&command, "argv")?)?;
        for (i, arg) in argv.iter().enumerate() {
            if arg.is_object() {
                require(i > 0, "unbound_intent", "")?;
                let pinned = pins(c, t, None)?;
                require(
                    py::within(&pinned, item(arg, "decision")?)?,
                    "unbound_intent",
                    "",
                )?;
                let decision = governing(c, item(arg, "decision")?, item(t, "project")?, None)?;
                let bound = match decision.filter(py::truthy) {
                    Some(d) => {
                        let field = item(arg, "field")?;
                        if py::within(item(&d, "answer")?, field)? {
                            Some(py::value::getitem_value(item(&d, "answer")?, field)?.clone())
                        } else {
                            None
                        }
                    }
                    None => None,
                };
                let Some(value) = bound else {
                    return Err(Error::new("unbound_intent", ""));
                };
                let bound = json!(canonical(&value).map_err(|_| Error::raised("ValueError"))?);
                match command.get_mut("argv") {
                    Some(Value::Array(items)) => items[i] = bound,
                    _ => return Err(Error::raised("TypeError")),
                }
            }
        }
        selected.push(command);
    }
    spec["commands"] = Value::Array(selected);
    Ok(())
}

// ---- Calls into other modules.

fn delivery_readiness_enroll(policy: &Value, prior: Option<&Value>) -> Result<Value, Error> {
    super::delivery_readiness::enroll(policy, prior)
}

fn intent_validate(c: &Store, project: &str, policy: &Value) -> Result<(), Error> {
    super::intent::validate(c, &json!(project), policy)
}

fn intent_pending(c: &Store, project: &Value, rule: &str) -> Result<Vec<Value>, Error> {
    super::intent::pending(c, project, &json!(rule))
}

fn intent_answer(
    c: &mut Store,
    project: &Value,
    q: &Value,
    a: &Value,
) -> Result<(Value, Value), Error> {
    let (values, follow_up) = super::intent::answer(c, project, q, a)?;
    Ok((
        values.unwrap_or(Value::Null),
        follow_up.unwrap_or(Value::Null),
    ))
}

fn intent_known(spec: &Value, decision: &Value) -> Result<Value, Error> {
    super::intent::known(spec, decision)
}

fn intent_reconcile(c: &mut Store, project: &Value, rules: Option<&[Value]>) -> Result<(), Error> {
    super::intent::reconcile(c, project, rules)
}

/// `intent` is in Rust: nothing to refuse before the effects that precede an `intent` call.
fn intent_ready(_what: &str) -> Result<(), Error> {
    Ok(())
}

fn intent_inspect(c: &mut Store, p: &Value, rule: &str) -> Result<Value, Error> {
    super::intent::inspect(c, p, &json!(rule))
}

fn intent_applicable(policy: &Value, t: &Value, command: &Value) -> Result<bool, Error> {
    super::intent::applicable(policy, t, command)
}

fn intent_check_rules(command: &Value) -> Result<Vec<Value>, Error> {
    super::intent::check_rules(command)
}

fn guardrail_capture(
    root: &std::path::Path,
    files: &quality_git::Files,
    report: &Value,
    repository: &str,
    native: &Value,
) -> Result<Value, Error> {
    super::guardrail_inventory::capture(root, files, report, repository, native)
}

fn guardrail_changes(c: &Store, project: &Value, records: &Value) -> Result<Value, Error> {
    super::guardrail_inventory::changes(c, project, records)
}

fn readiness_validate(mission: &Value) -> Result<(), Error> {
    super::readiness::validate(mission)
}

fn feedback_shared(c: &Store, t: &Value) -> Result<Value, Error> {
    Ok(Value::Array(super::feedback::shared(c, t)?))
}

fn ticket_refinement_feedback(c: &Store, t: &Value) -> Result<Value, Error> {
    super::ticket_refinement::feedback(c, t)
}

fn ticket_refinement_plan(c: &Store, p: &Value, t: &Value) -> Result<Value, Error> {
    super::ticket_refinement::plan(c, p, t, None)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};

    /// `vectors/gen_knowledge.py`: the pure helpers against Python's own results.
    #[test]
    fn matches_python_vectors() {
        for case in vectors("knowledge") {
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "words" => Ok(json!(words(&a[0]))),
                "source_kind" => Ok(json!(source_kind(a[0].as_str().unwrap()))),
                "page_text" => page_text(a[0].as_str().unwrap(), &a[1]).map(|t| json!(t)),
                "conforms" => conforms(&a[0], &a[1]).map(|b| json!(b)),
                other => panic!("{other}"),
            };
            check(&case, got);
        }
    }

    #[test]
    fn suffix_follows_python_3_14() {
        for (name, want) in [
            ("a.", "."),
            (".a", ""),
            ("a.b.", "."),
            ("a..", "."),
            ("foo.tar.gz", ".gz"),
            ("..", ""),
            ("..a.b", ".b"),
            ("", ""),
        ] {
            assert_eq!(suffix(name), want, "{name}");
        }
    }
}
