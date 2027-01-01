//! `millwright factory agent` and `factory mcp`: a literal port of `scripts/operator_agent.py`
//! (#234 step 4). `agent` previews or installs the operator skill for Codex or Claude Code and
//! prints the MCP registration. `mcp` serves scoped, read-only tools for one factory: each call
//! runs `factory.py` and passes on only a fixed vocabulary from its answer.
//!
//! Rust serves the command lines whose argparse result it can be sure of: options spelled in full
//! as `--name value` (a value not starting with `-`) or `--name=value`, flags bare. Help, usage
//! errors and `mcp --update-holds` or `--approve-hold` (the hold tools, which need the update
//! checks ported) go to the script before any effect, as does an environment Rust cannot read as
//! Python does (a path that is not UTF-8, or neither `MW_OPERATOR_HOME` nor `HOME` set).
//!
//! One known difference: a factory.py answer that holds a lone surrogate as raw UTF-16 or UTF-32
//! (never from factory.py, which writes ASCII) is a failed read here, as Rust cannot hold it.

use crate::mcp::{self, Failed, Product, Server};
use crate::pyj::{self, J, Options, dict, s};
use mw_engine::py;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::ffi::CString;
use std::io::Read;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

const SKILL: &str = "millwright-operator";
const CLIENTS: [(&str, &str); 2] = [("codex", ".agents"), ("claude", ".claude")];

struct Args {
    op: String,
    name: Option<String>,
    remote: bool,
    client: Option<String>,
    install: bool,
}

/// `re.fullmatch(factory_common.NAME, s)`: `[a-z][a-z0-9-]{0,30}[a-z0-9]`.
fn factory_name(s: &str) -> bool {
    let b = s.as_bytes();
    (2..=32).contains(&b.len())
        && b[0].is_ascii_lowercase()
        && b[1..]
            .iter()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'-')
        && b[b.len() - 1] != b'-'
}

fn parse(argv: &[String]) -> Option<Args> {
    let op = argv.first()?.clone();
    let (values, flags): (&[&str], &[&str]) = match op.as_str() {
        "agent" => (&["name", "client"], &["remote", "install"]),
        "mcp" => (&["name"], &["remote"]),
        _ => return None,
    };
    let mut a = Args {
        op,
        name: None,
        remote: false,
        client: None,
        install: false,
    };
    let mut i = 1;
    while i < argv.len() {
        let rest = argv[i].strip_prefix("--")?;
        i += 1;
        if flags.contains(&rest) {
            match rest {
                "remote" => a.remote = true,
                _ => a.install = true,
            }
            continue;
        }
        let (name, value) = match rest.split_once('=') {
            Some((n, v)) => (n, v.to_string()),
            None => {
                let v = argv.get(i)?;
                if v.starts_with('-') {
                    return None;
                }
                i += 1;
                (rest, v.clone())
            }
        };
        if !values.contains(&name) {
            return None;
        }
        match name {
            "name" => a.name = Some(value),
            _ => a.client = Some(value),
        }
    }
    // parser.error: an invalid choice or name, a missing requirement.
    if a.client
        .as_deref()
        .is_some_and(|c| !CLIENTS.iter().any(|(k, _)| *k == c))
        || a.name.as_deref().is_some_and(|n| !factory_name(n))
        || (a.op == "agent" && a.install && a.client.is_none())
        || (a.op == "mcp" && a.name.is_none())
    {
        return None;
    }
    Some(a)
}

/// `Path(__file__).resolve().parents[1]`.
fn resolved_root(root: &Path) -> Option<PathBuf> {
    let r = std::fs::canonicalize(root).ok()?;
    r.to_str()?;
    Some(r)
}

pub fn main(root: &Path, argv: &[String]) -> Result<bool, &'static str> {
    let a = parse(argv).ok_or("usage")?;
    let root = resolved_root(root).ok_or("root")?;
    if a.op == "agent" {
        let home = match std::env::var_os("HOME") {
            None => String::new(),
            Some(h) => h.into_string().map_err(|_| "home_not_utf8")?,
        };
        let raw = std::fs::read(root.join("skills").join(SKILL).join("SKILL.md"));
        umask();
        return Ok(agent(&root, &a, &home, raw.ok().as_deref()));
    }
    let version = crate::gateway::version(&root).ok_or("no_version")?;
    let home = operator_home().ok_or("operator_home")?;
    umask();
    let name = a.name.clone().unwrap_or_default();
    let mut server = Server::new(
        Operator::new(&root, &name, a.remote, home),
        "millwright-operator",
        &version,
    );
    Ok(mcp::serve(&mut server).is_ok())
}

fn umask() {
    // SAFETY: umask has no preconditions.
    #[allow(unsafe_code)]
    unsafe {
        libc::umask(0o077);
    }
}

// ---- factory agent ----

fn agent(root: &Path, a: &Args, home: &str, raw: Option<&[u8]>) -> bool {
    let mut plans = serde_json::Map::new();
    let clients: Vec<(&str, &str)> = match &a.client {
        Some(c) => CLIENTS.iter().copied().filter(|(k, _)| k == c).collect(),
        None => CLIENTS.to_vec(),
    };
    for (client, base) in clients {
        let plan = skill(base, a.install, home, raw)
            .unwrap_or_else(|| json!({"state": "unsafe_or_inaccessible"}));
        plans.insert(client.to_string(), plan);
    }
    let mut exe = root.join("bin/millwright");
    if !exe.is_file() {
        exe = root.join("target/release/millwright");
    }
    let exe = exe.to_str().unwrap_or_default().to_string();
    let name = a.name.clone().unwrap_or_else(|| "<name>".into());
    let mut launch = vec![
        exe.clone(),
        "factory".into(),
        "mcp".into(),
        "--name".into(),
        name.clone(),
    ];
    if a.remote {
        launch.push("--remote".into());
    }
    let label = format!("millwright-{name}");
    let mut codex = vec![
        json!("codex"),
        json!("mcp"),
        json!("add"),
        json!(label),
        json!("--"),
    ];
    let mut claude = vec![
        json!("claude"),
        json!("mcp"),
        json!("add"),
        json!("--scope"),
        json!("user"),
        json!(label),
        json!("--"),
    ];
    codex.extend(launch.iter().map(|x| json!(x)));
    claude.extend(launch.iter().map(|x| json!(x)));
    let config = json!({
        "name": a.name,
        "remote": a.remote,
        "command": exe,
        "args": launch[1..],
        "register": {"codex": codex, "claude": claude},
    });
    let ok = !a.install
        || a.client.as_ref().is_some_and(|c| {
            matches!(
                plans[c.as_str()]["state"].as_str(),
                Some("installed" | "current")
            )
        });
    let mut reply = json!({"schema": 1, "ok": ok, "result": {"skills": plans, "mcp": config}});
    if !ok {
        reply["reason"] = json!("skill_install_refused");
    }
    println!("{}", py::dumps(&reply, &py::Dumps::default()));
    ok
}

/// An open directory, closed when dropped.
struct Fd(i32);

impl Drop for Fd {
    fn drop(&mut self) {
        // SAFETY: the descriptor is ours and closed once.
        #[allow(unsafe_code)]
        unsafe {
            libc::close(self.0);
        }
    }
}

fn c(s: &str) -> Option<CString> {
    CString::new(s).ok()
}

#[allow(unsafe_code)]
fn fstat(fd: i32) -> Option<libc::stat> {
    // SAFETY: `st` is written by fstat before it is read.
    unsafe {
        let mut st: libc::stat = std::mem::zeroed();
        (libc::fstat(fd, &mut st) == 0).then_some(st)
    }
}

/// `check_owner(os.fstat(fd))`.
fn owned(fd: i32) -> Option<libc::stat> {
    // SAFETY: getuid has no preconditions.
    #[allow(unsafe_code)]
    let uid = unsafe { libc::getuid() };
    let st = fstat(fd)?;
    (st.st_uid == uid && u32::from(st.st_mode) & 0o022 == 0).then_some(st)
}

fn errno() -> i32 {
    std::io::Error::last_os_error().raw_os_error().unwrap_or(0)
}

/// `skill(client, install)`: the plan, or `None` where Python raises OSError or ValueError.
#[allow(unsafe_code)]
fn skill(base: &str, install: bool, home: &str, raw: Option<&[u8]>) -> Option<Value> {
    let raw = raw?;
    let home = crate::session::pure_path(home);
    if !home.starts_with('/') {
        return None;
    }
    let parts = [base, "skills", SKILL];
    let path = format!("{}/SKILL.md", join(&home, &parts.join("/")));
    let sha: String = Sha256::digest(raw)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    let plan = |state: &str| Some(json!({"path": path, "sha256": sha, "state": state}));
    let flags = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC;
    let home_c = c(&home)?;
    // SAFETY: every path is a NUL-terminated CString; each descriptor is owned by an `Fd`.
    let mut directory = Fd(unsafe { libc::open(home_c.as_ptr(), flags) });
    if directory.0 < 0 {
        return None;
    }
    for part in parts {
        owned(directory.0)?;
        let part_c = c(part)?;
        if install
            && unsafe { libc::mkdirat(directory.0, part_c.as_ptr(), 0o700) } != 0
            && errno() != libc::EEXIST
        {
            return None;
        }
        let child = unsafe { libc::openat(directory.0, part_c.as_ptr(), flags) };
        if child < 0 {
            return if errno() == libc::ENOENT {
                plan("create")
            } else {
                None
            };
        }
        directory = Fd(child);
    }
    owned(directory.0)?;
    let file = c("SKILL.md")?;
    let fd = unsafe {
        libc::openat(
            directory.0,
            file.as_ptr(),
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        if errno() != libc::ENOENT {
            return None;
        }
        if !install {
            return plan("create");
        }
        let mut token = [0u8; 12];
        let random = std::fs::File::open("/dev/urandom").and_then(|mut f| f.read_exact(&mut token));
        random.ok()?;
        let tmp: String = format!(
            ".skill-{}",
            token.iter().map(|b| format!("{b:02x}")).collect::<String>()
        );
        let tmp_c = c(&tmp)?;
        let out = unsafe {
            libc::openat(
                directory.0,
                tmp_c.as_ptr(),
                libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_CLOEXEC,
                0o600 as libc::c_uint,
            )
        };
        if out < 0 {
            return None;
        }
        let published = (|| {
            let out = Fd(out);
            let mut written = 0;
            while written < raw.len() {
                let n = unsafe {
                    libc::write(out.0, raw[written..].as_ptr().cast(), raw.len() - written)
                };
                if n < 0 {
                    if errno() == libc::EINTR {
                        continue;
                    }
                    return false;
                }
                written += n as usize;
            }
            if unsafe { libc::fsync(out.0) } != 0 {
                return false;
            }
            drop(out);
            unsafe { libc::linkat(directory.0, tmp_c.as_ptr(), directory.0, file.as_ptr(), 0) == 0 }
        })();
        let removed = unsafe { libc::unlinkat(directory.0, tmp_c.as_ptr(), 0) } == 0;
        return if published && removed {
            plan("installed")
        } else {
            None
        };
    }
    let fd = Fd(fd);
    // `os.fdopen(fd, "rb")` raises IsADirectoryError before anything is checked.
    if u32::from(fstat(fd.0)?.st_mode) & u32::from(libc::S_IFMT) == u32::from(libc::S_IFDIR) {
        return None;
    }
    let info = owned(fd.0)?;
    let regular = u32::from(info.st_mode) & u32::from(libc::S_IFMT) == u32::from(libc::S_IFREG);
    if !regular || info.st_nlink != 1 || info.st_size != raw.len() as libc::off_t {
        return plan("conflict");
    }
    // `stream.read(len(raw) + 1)`: until that many bytes or the end.
    let mut got = vec![0u8; raw.len() + 1];
    let mut n = 0;
    while n < got.len() {
        let r = unsafe { libc::read(fd.0, got[n..].as_mut_ptr().cast(), got.len() - n) };
        if r < 0 {
            if errno() == libc::EINTR {
                continue;
            }
            return None;
        }
        if r == 0 {
            break;
        }
        n += r as usize;
    }
    if &got[..n] != raw {
        return plan("conflict");
    }
    plan("current")
}

// ---- factory mcp ----

/// `Path(os.environ.get("MW_OPERATOR_HOME", Path.home() / ".millwright-operator"))` as text.
fn operator_home() -> Option<String> {
    if let Some(h) = std::env::var_os("MW_OPERATOR_HOME") {
        return Some(crate::session::pure_path(&h.into_string().ok()?));
    }
    // `os.path.expanduser("~")` with HOME set: HOME without trailing slashes, or "/".
    let home = std::env::var_os("HOME")?.into_string().ok()?;
    let home = home.trim_end_matches('/');
    let home = if home.is_empty() { "/" } else { home };
    Some(join(
        &crate::session::pure_path(home),
        ".millwright-operator",
    ))
}

/// `str(PurePosixPath(base) / name)` for a normalised base and one plain name.
fn join(base: &str, name: &str) -> String {
    if base.ends_with('/') {
        format!("{base}{name}")
    } else {
        format!("{base}/{name}")
    }
}

const CHECKS: [(&str, &str); 22] = [
    (
        "infrastructure",
        "Verify the target infrastructure and deployment state.",
    ),
    (
        "storage",
        "Verify the mounted data volume and available capacity.",
    ),
    (
        "backups",
        "Review backup configuration and confirm recoverability.",
    ),
    (
        "service",
        "Check the controller service on the approved host.",
    ),
    (
        "worker",
        "Verify worker enrollment, capacity and qualification.",
    ),
    (
        "restore",
        "Verify a recovery drill in an isolated environment.",
    ),
    (
        "restart",
        "Check service startup and recovery after restart.",
    ),
    (
        "ssh",
        "Check the approved owner key and host identity through the operator.",
    ),
    ("rex", "Check the configured Rex connection."),
    (
        "tailscale",
        "Verify private network enrollment and reachability.",
    ),
    (
        "observe",
        "Check the live factory view in the operator's Rex session.",
    ),
    (
        "converse",
        "Check the agent login, its Rex session and one verified test question.",
    ),
    (
        "claude_session",
        "Check the Rex session named claude. The owner signs in there.",
    ),
    (
        "codex_session",
        "Check the Rex session named codex. The owner signs in there.",
    ),
    (
        "updates",
        "Read factory updates NAME for the installed and newest release and what holds an update back.",
    ),
    (
        "claude",
        "Check the Claude Code login and separately verify the authorized worker profile.",
    ),
    (
        "codex",
        "Check the Codex login and separately verify the authorized worker profile.",
    ),
    (
        "autonomous",
        "Review commissioning prerequisites and delegation before enabling automation.",
    ),
    (
        "project",
        "Confirm which project the operator has authorized.",
    ),
    (
        "route",
        "Verify the intended integration and its access scope.",
    ),
    ("mission", "Review project mission gaps with the owner."),
    ("health", "Inspect factory health and unresolved alerts."),
];
const STATES: [&str; 4] = ["ready", "partial", "unknown", "blocked"];

/// How a read ends other than with a view.
enum Fail {
    /// `require(...)`: `ToolError("invalid_factory_view")`.
    View,
    /// Anything the operator catches: `ToolError(failure)`.
    Read,
}

/// `data[key]`: KeyError or TypeError (a read failure) unless `data` is a dict holding `key`.
fn at<'a>(data: &'a J, key: &str) -> Result<&'a J, Fail> {
    data.get(key).ok_or(Fail::Read)
}

fn require(ok: bool) -> Result<(), Fail> {
    if ok { Ok(()) } else { Err(Fail::View) }
}

/// `x in (a, b, ...)` for strings.
fn one_of(x: &J, options: &[&str]) -> bool {
    matches!(x, J::Str(v) if options.iter().any(|o| o.as_bytes() == v.as_slice()))
}

/// `type(x) is int` and its value when it fits.
fn small_int(x: &J) -> Option<i128> {
    match x {
        J::Int(n) => {
            if n.digits == "0" {
                return Some(0);
            }
            let digits = n.digits.len() as i128 + n.exp;
            if digits > 30 {
                return Some(if n.neg { i128::MIN } else { i128::MAX });
            }
            let v: i128 = format!("{}{}", n.digits, "0".repeat(n.exp as usize))
                .parse()
                .ok()?;
            Some(if n.neg { -v } else { v })
        }
        _ => None,
    }
}

fn view(op: &str, name: &str, data: &J) -> Result<J, Fail> {
    require(
        pyj::is_dict(data)
            && *at(data, "name")? == s(name)
            && one_of(at(data, "provider")?, &["aws", "ssh"]),
    )?;
    let mut public = vec![
        ("name", s(name)),
        ("provider", at(data, "provider")?.clone()),
        ("cached", J::Bool(op != "status")),
    ];
    if op == "show" {
        let sha = at(data, "plan_sha256")?;
        let J::Str(text) = sha else {
            return Err(Fail::Read); // re.fullmatch on a non-string: TypeError.
        };
        require(
            text.len() == 64
                && text
                    .iter()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(b)),
        )?;
        let slots = at(data, "slots")?;
        require(small_int(slots).is_some_and(|n| (1..=128).contains(&n)))?;
        require(
            matches!(at(data, "rex")?, J::Bool(_)) && matches!(at(data, "tailscale")?, J::Bool(_)),
        )?;
        let price = at(at(data, "estimate")?, "monthly_usd")?;
        let ok = match price {
            J::Null => true,
            J::Int(n) => !n.neg || n.digits == "0",
            J::Float(n) => {
                let text = format!("{}{}e{}", if n.neg { "-" } else { "" }, n.digits, n.exp);
                text.parse::<f64>().is_ok_and(|f| f >= 0.0 && f.is_finite())
            }
            _ => false,
        };
        require(ok)?;
        let mut counts = Vec::new();
        for (field, count) in [
            ("agents", "agents_count"),
            ("resources", "resources_count"),
            ("permissions", "permissions_count"),
        ] {
            let J::List(items) = at(data, field)? else {
                return Err(Fail::View);
            };
            counts.push((count, pyj::int(items.len() as i64)));
        }
        public.extend(counts);
        public.extend([
            ("plan_sha256", sha.clone()),
            ("slots", slots.clone()),
            ("rex", at(data, "rex")?.clone()),
            ("tailscale", at(data, "tailscale")?.clone()),
            ("estimated_monthly_usd", price.clone()),
            (
                "next",
                s("Review the full plan, pricing scope and permissions locally before approval."),
            ),
        ]);
        return Ok(dict(public));
    }
    let state = at(data, "state")?;
    require(one_of(state, &STATES) && matches!(at(data, "autonomous")?, J::Bool(_)))?;
    let observed = at(data, "observed")?;
    require(matches!(observed, J::Int(n) if !n.neg && n.digits != "0"))?;
    let J::List(items) = at(data, "checks")? else {
        return Err(Fail::View);
    };
    require(items.len() <= 256)?;
    let mut checks = Vec::new();
    for (i, item) in items.iter().enumerate() {
        let i = i + 1;
        let item_state = at(item, "state")?;
        require(
            one_of(
                item_state,
                &[
                    "ready",
                    "partial",
                    "unknown",
                    "blocked",
                    "restricted",
                    "off",
                ],
            ) && one_of(at(item, "owner")?, &["human", "agent", "none"]),
        )?;
        let id = at(item, "id")?;
        require(matches!(id, J::Str(_)))?;
        let key = CHECKS
            .iter()
            .find(|(k, _)| one_of(id, &[k]))
            .map_or("other", |(k, _)| k);
        let mut row = vec![
            ("number", pyj::int(i as i64)),
            ("id", s(key)),
            ("state", item_state.clone()),
            ("owner", at(item, "owner")?.clone()),
        ];
        if !one_of(item_state, &["ready", "restricted", "off"]) {
            let next = CHECKS.iter().find(|(k, _)| *k == key).map_or_else(
                || format!("Review check {i} locally with millwright factory steps {name}."),
                |(_, v)| v.to_string(),
            );
            row.push(("next", s(&next)));
        }
        checks.push(dict(row));
    }
    public.extend([
        ("state", state.clone()),
        ("autonomous", at(data, "autonomous")?.clone()),
        ("observed", observed.clone()),
        ("checks", J::List(checks)),
    ]);
    Ok(dict(public))
}

/// `operator_agent.Operator` without the hold tools.
struct Operator {
    root: PathBuf,
    name: String,
    home: String,
    tools: Vec<(String, J)>,
}

impl Operator {
    fn new(root: &Path, name: &str, remote: bool, home: String) -> Operator {
        let mut tools = vec![
            (
                "factory_plan".to_string(),
                mcp::tool(
                    "factory_plan",
                    &format!("Review the last local plan for {name}."),
                    vec![],
                    true,
                ),
            ),
            (
                "factory_needs".to_string(),
                mcp::tool(
                    "factory_needs",
                    &format!("Review cached onboarding needs for {name}."),
                    vec![],
                    true,
                ),
            ),
        ];
        if remote {
            let mut spec = mcp::tool(
                "factory_status",
                &format!("Request a live read-only readiness check for {name}."),
                vec![],
                true,
            );
            crate::gateway::open_world(&mut spec);
            tools.push(("factory_status".to_string(), spec));
        }
        Operator {
            root: root.to_path_buf(),
            name: name.to_string(),
            home,
            tools,
        }
    }

    /// `private(path)`: a directory we own that no one else may use.
    fn private(path: &str) -> bool {
        // SAFETY: getuid has no preconditions.
        #[allow(unsafe_code)]
        let uid = unsafe { libc::getuid() };
        std::fs::symlink_metadata(path)
            .is_ok_and(|m| m.is_dir() && m.uid() == uid && m.mode() & 0o077 == 0)
    }

    fn read(&self, op: &str) -> Result<J, Fail> {
        // Missing state must leave the filesystem untouched even on first use.
        require(self.home.starts_with('/'))?;
        let folder = join(&self.home, &self.name);
        if !Self::private(&self.home) || !Self::private(&folder) {
            return Err(Fail::Read);
        }
        let config =
            std::fs::symlink_metadata(format!("{folder}/factory.json")).map_err(|_| Fail::Read)?;
        require(config.file_type().is_file())?;
        let mut cmd = Command::new("python3");
        cmd.args(["-I", "-B"])
            .arg(self.root.join("scripts/factory.py"))
            .args([op, &self.name])
            .env_remove("MW_HOME");
        let (code, out) =
            crate::ci::run(cmd, Some(Vec::new()), Duration::from_secs(90)).ok_or(Fail::Read)?;
        if code != Some(0) || out.len() > 1048576 {
            return Err(Fail::Read);
        }
        let reply = pyj::loads_bytes(&out, Options::default()).ok_or(Fail::Read)?;
        if *at(&reply, "ok")? != J::Bool(true) {
            return Err(Fail::Read);
        }
        view(op, &self.name, at(&reply, "result")?)
    }
}

impl Product for Operator {
    fn tools(&self) -> &[(String, J)] {
        &self.tools
    }

    fn invoke(&self, name: &str, args: &J) -> Result<J, Failed> {
        if !pyj::keys(args).is_empty() {
            return Err(Failed::Tool("invalid_scope".into()));
        }
        let op = match name {
            "factory_plan" => "show",
            "factory_status" => "status",
            _ => "steps",
        };
        let outcome = self
            .read(op)
            .and_then(|v| mcp::result(v, false).map_err(|_| Fail::Read));
        match outcome {
            Ok(r) => Ok(r),
            Err(Fail::View) => Err(Failed::Tool("invalid_factory_view".into())),
            Err(Fail::Read) => Err(Failed::Tool("factory_read_failed".into())),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn argv(words: &[&str]) -> Vec<String> {
        words.iter().map(|w| w.to_string()).collect()
    }

    #[test]
    fn only_certain_command_lines_are_served() {
        for ok in [
            &["agent"][..],
            &[
                "agent",
                "--client",
                "codex",
                "--install",
                "--name=forge",
                "--remote",
            ],
            &["agent", "--install", "--client=claude", "--client", "codex"],
            &["mcp", "--name", "forge"],
            &["mcp", "--remote", "--name", "a1", "--remote"],
        ] {
            assert!(parse(&argv(ok)).is_some(), "{ok:?}");
        }
        for no in [
            &["mcp"][..],
            &["agent", "--install"],
            &["agent", "--client", "other"],
            &["agent", "--cli", "codex"],
            &["agent", "--remote=1"],
            &["agent", "-h"],
            &["agent", "extra"],
            &["mcp", "--name", "forge", "--update-holds", "--remote"],
            &["mcp", "--name", "forge", "--approve-hold", "x"],
            &["mcp", "--name", "Forge"],
            &["mcp", "--name", "forge-"],
            &["mcp", "--name", "f"],
            &["mcp", "--name", "--remote"],
            &["mcp", "--name"],
            &["mcp", "--name", "forge", "--install"],
            &["other"],
        ] {
            assert!(parse(&argv(no)).is_none(), "{no:?}");
        }
        assert!(factory_name(&"a".repeat(32)) && !factory_name(&"a".repeat(33)));
    }
}
