//! `millwright enroll`: a port of `scripts/enroll.py` (with `enroll_github.py`,
//! `enroll_placement.py` and the parts of `factory_common.py` and `factory_login.py` it uses).
//! Preview or reconcile a project from committed sources. Never grants execution or publishing
//! rights.
//!
//! The host side stays `scripts/enroll_host.py`: it runs where the factory is (over `ssh` with
//! `python3 -c`, or locally), and the plan binds its digest. `MW_ENGINE=python` still runs the
//! script. Where Rust cannot hold a value exactly (JSON serde cannot keep, a file name that is not
//! UTF-8) and nothing has had an effect yet, the script runs instead, with a line in the fallback
//! record. Once something has (a GitHub creation receipt, an applied enrollment), such a value is
//! refused with the reason Python gives for an unreadable reply.

mod github;
mod placement;

use crate::argparse::{Arg, Kind, Parsed, Parser};
use crate::ci::{self, encode, sha};
use crate::pyj::{self, J};
use mw_engine::ops::{enroll_inventory, quality_assets, quality_git};
use mw_engine::py::{self, Dumps};
use mw_engine::pylib::json as pyjson;
use mw_engine::pylib::path::realpath;
use serde_json::{Map, Value, json};
use std::collections::HashMap;
use std::fs;
use std::io::{Read, Seek, Write};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{LazyLock, Mutex};
use std::time::{Duration, Instant};

const NAME: &str = r"[a-z][a-z0-9-]{0,30}[a-z0-9]";
const ID: &str = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}";
const REGION: &str = r"(?!cn-|us-gov-|us-iso)[a-z]{2}(-[a-z]+)+-[0-9]+";
const AGE_CLASSIC: &str = "age1[023456789acdefghjklmnpqrstuvwxyz]{58}";
const BRANCH: &str = r"[a-zA-Z0-9_][a-zA-Z0-9_./-]{0,199}";
const EFFECT: &str = "Prepare private checkouts, Git mirrors, intelligence and inventory. No job or publishing grants.";

/// How a Python exception would leave `enroll.py`.
#[derive(Debug)]
pub(crate) enum Fail {
    /// `factory_common.Invalid(reason)`.
    Invalid(String),
    /// `core.Error`: its code is the reason.
    Code(String),
    /// Any other exception: `operator_input_or_transport_error`.
    Other,
    /// Rust cannot reproduce the script here, and nothing has had an effect yet.
    Python(&'static str),
    /// `enroll.Stops`: the controller took nothing in, and says why.
    Stops(Map<String, Value>),
}

pub(crate) type R<T> = Result<T, Fail>;

impl From<ci::Fail> for Fail {
    fn from(e: ci::Fail) -> Self {
        match e {
            ci::Fail::Invalid(r) => Fail::Invalid(r),
            _ => Fail::Other,
        }
    }
}

impl From<mw_store::Error> for Fail {
    fn from(e: mw_store::Error) -> Self {
        if e.code == mw_store::FALLBACK {
            Fail::Python("engine_fallback")
        } else if e.exception.is_some() {
            Fail::Other
        } else {
            Fail::Code(e.code)
        }
    }
}

pub(crate) fn require(ok: bool, reason: &str) -> R<()> {
    if ok {
        Ok(())
    } else {
        Err(Fail::Invalid(reason.to_string()))
    }
}

static EFFECTED: AtomicBool = AtomicBool::new(false);

/// Something has had an effect: from here on a value Rust cannot hold is refused, not handed to
/// the script.
pub(crate) fn effect() {
    EFFECTED.store(true, Ordering::SeqCst);
}

/// A reply Rust cannot hold exactly: the script before any effect, else `refusal`.
pub(crate) fn exact_reply(why: &'static str, refusal: Fail) -> Fail {
    if EFFECTED.load(Ordering::SeqCst) {
        refusal
    } else {
        Fail::Python(why)
    }
}

/// `type(v) is int`.
pub(crate) fn is_int(v: &Value) -> bool {
    v.is_i64() || v.is_u64()
}

fn int_of(v: &Value) -> i128 {
    v.as_i64()
        .map(i128::from)
        .or_else(|| v.as_u64().map(i128::from))
        .unwrap_or(0)
}

/// `factory_common.valid(pattern, v)` for a string: `re.fullmatch` and no `..`.
pub(crate) fn valid(pattern: &str, v: &str) -> bool {
    static CACHE: LazyLock<Mutex<HashMap<String, &'static mw_engine::pylib::re::Regex>>> =
        LazyLock::new(|| Mutex::new(HashMap::new()));
    let re = {
        let mut cache = CACHE.lock().unwrap();
        *cache
            .entry(pattern.to_string())
            .or_insert_with(|| Box::leak(Box::new(mw_engine::pylib::re::Regex::new(pattern))))
    };
    re.fullmatch(v).is_some() && !v.contains("..")
}

fn valid_value(pattern: &str, v: &Value) -> bool {
    v.as_str().is_some_and(|s| valid(pattern, s))
}

// ---- paths ----

/// `str(PurePosixPath(s))`: repeated and trailing slashes and `.` parts dropped; exactly two
/// leading slashes kept.
fn norm(s: &str) -> String {
    let root = if s.starts_with("//") && !s.starts_with("///") {
        "//"
    } else if s.starts_with('/') {
        "/"
    } else {
        ""
    };
    let parts: Vec<&str> = s
        .split('/')
        .filter(|p| !p.is_empty() && *p != ".")
        .collect();
    let out = format!("{root}{}", parts.join("/"));
    if out.is_empty() { ".".into() } else { out }
}

/// `PurePosixPath(s).name`.
fn name_of(s: &str) -> String {
    let n = norm(s);
    if n == "/" || n == "//" || n == "." {
        return String::new();
    }
    n.rsplit('/').next().unwrap_or_default().to_string()
}

/// `Path(s).absolute()`.
fn absolute(s: &str) -> String {
    let n = norm(s);
    if n.starts_with('/') {
        return n;
    }
    let cwd = std::env::current_dir()
        .map(|d| d.to_string_lossy().into_owned())
        .unwrap_or_default();
    if n == "." {
        cwd
    } else {
        norm(&format!("{cwd}/{n}"))
    }
}

/// A path's text, when it is UTF-8; Python would carry other bytes as surrogates.
fn utf8(p: &Path) -> R<String> {
    p.to_str()
        .map(str::to_string)
        .ok_or(Fail::Python("non_utf8_path"))
}

/// `Path(value).expanduser()` for a value starting with `~/`.
fn expanduser(value: &str) -> R<String> {
    let home = utf8(&ci::home())?;
    let home = home.trim_end_matches('/');
    let home = if home.is_empty() { "/" } else { home };
    Ok(format!("{home}{}", &value[1..]))
}

/// `Path(p).resolve(strict=True)`: FileNotFoundError (or a symlink loop) where a part is missing.
fn resolve_strict(p: &str) -> R<String> {
    let lax = realpath(&norm(p));
    fs::metadata(&lax).map_err(|_| Fail::Other)?;
    Ok(lax)
}

/// `factory_common.read(path)`: a private JSON file of at most 1 MiB, with no repeated key.
pub(crate) fn read(path: &Path) -> R<Value> {
    let text = utf8(path)?;
    let name = name_of(&text);
    let reason = if [
        "plan.json",
        "status.json",
        "inspection.json",
        "factory.json",
    ]
    .contains(&name.as_str())
    {
        format!("missing_{}", name.trim_end_matches(".json"))
    } else {
        "invalid_file".into()
    };
    let ok = path.is_file()
        && !path.is_symlink()
        && fs::metadata(path).is_ok_and(|m| m.len() <= 1024 * 1024);
    require(ok, &reason)?;
    let bytes = fs::read(path).map_err(|_| Fail::Other)?;
    // Python raises whichever of a syntax error or a repeated key it meets first: let it say.
    let decoded = pyjson::decode(&bytes).map_err(|_| Fail::Python("unreadable_json"))?;
    let tree = pyjson::loads(&decoded.text, pyjson::Options::default())
        .map_err(|_| Fail::Python("unreadable_json"))?;
    require(!ci::repeats(&tree), "duplicate_field")?;
    if decoded.surrogates {
        return Err(Fail::Python("inexact_json"));
    }
    pyj::exact(&tree).ok_or(Fail::Python("inexact_json"))
}

// ---- arguments ----

struct Args {
    sources: Vec<String>,
    workspace: Option<String>,
    project: Option<String>,
    branch: Option<String>,
    add: bool,
    policy: Option<String>,
    recover_references: bool,
    preserve_assets: Option<String>,
    issue_ownership: Option<String>,
    factory: Option<String>,
    local: bool,
    ssh_config: Option<String>,
    approve: Option<String>,
    check: bool,
    branch_rules: bool,
    create_private: bool,
    approve_create: Option<String>,
}

fn parser() -> Parser {
    let opt = |dest, flag, metavar, kind, help| Arg {
        dest,
        flag,
        metavar,
        kind,
        required: false,
        help,
    };
    Parser {
        prog: "millwright enroll",
        description: "Preview or reconcile a project from committed sources. Never grants execution or publishing rights.",
        args: vec![
            opt(
                "sources",
                "",
                "[NAME=]SOURCE",
                Kind::Many,
                "GitHub OWNER/REPO, github.com URL, or an explicit local Git path",
            ),
            opt(
                "workspace",
                "--workspace",
                "WORKSPACE",
                Kind::Text,
                "Discover immediate Git roots in this operator directory",
            ),
            opt(
                "project",
                "--project",
                "PROJECT",
                Kind::Text,
                "Stable project ID. Defaults to first repository or workspace name",
            ),
            opt(
                "branch",
                "--branch",
                "BRANCH",
                Kind::Text,
                "Explicit source branch for all selected repositories",
            ),
            opt(
                "add",
                "--add",
                "",
                Kind::Flag,
                "Add one repository to the project named with --project. What the project knows and did stays",
            ),
            opt(
                "policy",
                "--policy",
                "POLICY",
                Kind::Text,
                "With --add, private JSON of the whole policy that the project has from then on",
            ),
            opt(
                "recover_references",
                "--recover-references",
                "",
                Kind::Flag,
                "Recover original managed checkouts from verified mirrors after a paused restore",
            ),
            opt(
                "preserve_assets",
                "--preserve-assets",
                "PRESERVE_ASSETS",
                Kind::Text,
                "Private JSON of pinned archives retained in Git only. Disables artifact deployment.",
            ),
            opt(
                "issue_ownership",
                "--issue-ownership",
                "{factory,shared}",
                Kind::Choice(&["factory", "shared"]),
                "Default GitHub intake for this project. Factory takes all issues (default), shared uses a label",
            ),
            opt(
                "factory",
                "--factory",
                "FACTORY",
                Kind::Text,
                "Registered remote factory",
            ),
            opt(
                "local",
                "--local",
                "",
                Kind::Flag,
                "Use MW_HOME, setting up an empty home on approval",
            ),
            opt(
                "ssh_config",
                "--ssh-config",
                "SSH_CONFIG",
                Kind::Text,
                "Trusted OpenSSH configuration for this factory",
            ),
            opt(
                "approve",
                "--approve",
                "APPROVE",
                Kind::Text,
                "Apply this enrollment digest after reviewing the preview",
            ),
            opt(
                "check",
                "--check",
                "",
                Kind::Flag,
                "Verify exact source pins, scope and private storage",
            ),
            opt(
                "branch_rules",
                "--branch-rules",
                "",
                Kind::Flag,
                "Read GitHub branch and rule evidence for one NAME=OWNER/REPO. No enrollment.",
            ),
            opt(
                "create_private",
                "--create-private",
                "",
                Kind::Flag,
                "Separately preview a new private GitHub repo",
            ),
            opt(
                "approve_create",
                "--approve-create",
                "APPROVE_CREATE",
                Kind::Text,
                "With --create-private, approve repository creation only",
            ),
        ],
        exclusive: &[
            &["factory", "local"],
            &["approve", "check", "branch_rules", "create_private"],
        ],
    }
}

// ---- factory_common and factory_login ----

fn truthy(v: &Value) -> bool {
    py::truthy(v)
}

fn get<'a>(d: &'a Value, key: &str) -> &'a Value {
    d.get(key).unwrap_or(&Value::Null)
}

/// `d[key]`: KeyError (or TypeError) otherwise.
fn at<'a>(d: &'a Value, key: &str) -> R<&'a Value> {
    d.get(key).ok_or(Fail::Other)
}

/// `factory_common.validate(config)`: a registered factory's configuration, with its defaults.
fn validate(config: &Value) -> R<Value> {
    let provider = get(config, "provider");
    require(
        config.is_object() && (provider == "aws" || provider == "ssh"),
        "invalid_provider",
    )?;
    let aws = provider == "aws";
    let mut c = Map::new();
    let common = json!({"slots": 1, "agents": [], "projects": [], "routes": []});
    let own = if aws {
        json!({"profile": "", "instanceType": "m7i.xlarge", "storageGiB": 200, "backupRecipient": "",
               "sshKey": "", "tailscaleParameter": "", "rex": false})
    } else {
        json!({"home": "/srv/millwright/home", "prefix": "/srv/millwright/platform",
               "feed": "/srv/millwright/feed"})
    };
    for part in [&common, &own, config] {
        for (k, v) in part.as_object().unwrap() {
            c.insert(k.clone(), v.clone());
        }
    }
    let mut fields: Vec<&str> = if aws {
        vec![
            "provider",
            "account",
            "region",
            "vpc",
            "subnet",
            "az",
            "ami",
            "bucket",
            "publicIpv4",
            "cpuCredits",
            "profile",
            "instanceType",
            "storageGiB",
            "backupRecipient",
            "sshKey",
            "tailscaleParameter",
            "rex",
        ]
    } else {
        vec![
            "provider", "host", "hostname", "home", "prefix", "feed", "trust",
        ]
    };
    fields.extend(["slots", "agents", "projects", "routes"]);
    if aws {
        // Preserve previous registration hashes.
        fields.retain(|f| !matches!(*f, "publicIpv4" | "cpuCredits") || c.contains_key(*f));
    }
    require(
        c.len() == fields.len() && fields.iter().all(|f| c.contains_key(*f)),
        "unexpected_or_missing_config_fields",
    )?;
    let cv = Value::Object(c.clone());
    require(
        c.get("publicIpv4").is_none_or(Value::is_boolean),
        "invalid_public_ipv4",
    )?;
    let credits = c.get("cpuCredits").cloned().unwrap_or(json!("standard"));
    require(
        credits == "standard" || credits == "unlimited",
        "invalid_cpu_credits",
    )?;
    if credits != "standard" {
        let kind = c.get("instanceType").cloned().unwrap_or(json!(""));
        // `re.fullmatch` on something other than a string is a TypeError.
        let kind = kind.as_str().ok_or(Fail::Other)?;
        let burstable = mw_engine::pylib::re::Regex::new(r"t3a?\.[a-z0-9]+")
            .fullmatch(kind)
            .is_some();
        require(burstable, "cpu_credits_need_burstable_instance")?;
    }
    let slots = &c["slots"];
    require(
        is_int(slots) && (1..=128).contains(&int_of(slots)),
        "invalid_slots",
    )?;
    for group in ["agents", "projects", "routes"] {
        let ok = match &c[group] {
            Value::Array(items) => {
                items.len() <= 32
                    && items.iter().all(|i| valid_value(ID, i))
                    && items
                        .iter()
                        .enumerate()
                        .all(|(n, i)| !items[..n].contains(i))
            }
            _ => false,
        };
        require(ok, &format!("invalid_{group}"))?;
    }
    let agents = c["agents"].as_array().unwrap();
    require(
        agents.iter().all(|a| a == "claude" || a == "codex"),
        "invalid_agents",
    )?;
    if !aws {
        require(
            valid_value(ID, &c["host"]) && valid_value(ID, &c["hostname"]),
            "invalid_host",
        )?;
        for k in ["feed", "prefix", "home", "trust"] {
            let ok = c[k]
                .as_str()
                .is_some_and(|v| valid(r"/[A-Za-z0-9_/.-]+", v) && norm(v) == v);
            require(ok, &format!("invalid_{k}"))?;
        }
        return Ok(cv);
    }
    let hex = |k: &str| format!("{k}-(?:[a-f0-9]{{8}}|[a-f0-9]{{17}})");
    let patterns: Vec<(&str, String)> = vec![
        ("account", "[0-9]{12}".into()),
        ("region", REGION.into()),
        ("profile", "[a-zA-Z0-9_.-]{0,100}".into()),
        ("instanceType", r"[a-z][a-z0-9-]*\.[a-z0-9]+".into()),
        ("bucket", "[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]".into()),
        // The stock Ubuntu bootstrap installs a version without hybrid recipients.
        ("backupRecipient", format!("(?:{AGE_CLASSIC})?")),
        (
            "sshKey",
            "(ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43})?".into(),
        ),
        ("tailscaleParameter", "(?:/[A-Za-z0-9_.-]+)*".into()),
        ("vpc", hex("vpc")),
        ("subnet", hex("subnet")),
        ("ami", hex("ami")),
    ];
    for (k, pattern) in &patterns {
        require(valid_value(pattern, &c[*k]), &format!("invalid_{k}"))?;
    }
    let region = c["region"].as_str().unwrap();
    let escaped: String = region
        .chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || ch == '_' {
                ch.to_string()
            } else {
                format!("\\{ch}")
            }
        })
        .collect();
    require(
        valid_value(&format!("{escaped}[a-z]"), &c["az"]),
        "invalid_az",
    )?;
    let storage = &c["storageGiB"];
    require(
        is_int(storage) && (20..=16384).contains(&int_of(storage)),
        "invalid_storage",
    )?;
    let rex = &c["rex"];
    require(
        rex.is_boolean() && (rex == &Value::Bool(false) || truthy(&c["sshKey"])),
        "rex_requires_ssh_public_key",
    )?;
    Ok(cv)
}

/// `factory_login.local_home()`.
fn local_home() -> R<String> {
    let text = match std::env::var_os("MW_HOME") {
        Some(h) => {
            String::from_utf8(h.as_bytes().to_vec()).map_err(|_| Fail::Python("non_utf8_path"))?
        }
        None => format!("{}/.millwright", utf8(&ci::home())?),
    };
    Ok(realpath(&norm(&text)))
}

/// `factory_login.connection(path, c, config)`: the `ssh` arguments and the host alias.
fn connection(path: &Path, c: &Value, config: Option<&str>) -> R<(Vec<String>, Value)> {
    let mut args: Vec<String> = [
        "ssh",
        "-oBatchMode=yes",
        "-oStrictHostKeyChecking=yes",
        "-oClearAllForwardings=yes",
        "-oForwardAgent=no",
        "-oForwardX11=no",
        "-oConnectTimeout=10",
        "-oControlPath=none",
    ]
    .map(String::from)
    .to_vec();
    let file = match config {
        Some(c) => norm(c),
        None => format!("{}/login.ssh", utf8(path)?),
    };
    let f = Path::new(&file);
    if config.is_some() || f.exists() || f.is_symlink() {
        // SAFETY: getuid cannot fail.
        #[allow(unsafe_code)]
        let uid = unsafe { libc::getuid() };
        let ok = f.is_file()
            && !f.is_symlink()
            && fs::metadata(f).is_ok_and(|m| m.uid() == uid && m.mode() & 0o022 == 0);
        require(ok, "unsafe_ssh_config")?;
        args.extend(["-F".into(), absolute(&file)]);
    }
    let alias = match c.get("host") {
        Some(h) => h.clone(),
        None => json!(name_of(&utf8(path)?)),
    };
    Ok((args, alias))
}

// ---- enroll ----

struct Ctx {
    /// The install root (`SCRIPTS.parent`), resolved as `Path(__file__).resolve()` is.
    root: String,
}

impl Ctx {
    fn host_script(&self) -> PathBuf {
        PathBuf::from(format!("{}/scripts/enroll_host.py", self.root))
    }

    fn host_sha(&self) -> R<String> {
        let bytes = fs::read(self.host_script()).map_err(|_| Fail::Other)?;
        Ok(sha(&bytes))
    }
}

/// `destination(a, base)`: the target and the transport (`[]` for this machine).
fn destination(ctx: &Ctx, a: &mut Args, base: &Path) -> R<(Map<String, Value>, Vec<String>)> {
    if !a.local && a.factory.is_none() {
        let mut choices = Vec::new();
        for entry in fs::read_dir(base).map_err(|_| Fail::Other)? {
            let p = entry.map_err(|_| Fail::Other)?.path();
            let Some(name) = p.file_name().and_then(|n| n.to_str()) else {
                continue;
            };
            if valid(NAME, name)
                && !p.is_symlink()
                && p.join("deployment.json").is_file()
                && p.join("factory.json").is_file()
            {
                choices.push(name.to_string());
            }
        }
        let local = Path::new(&local_home()?).join("state.db").is_file();
        require(
            choices.len() + usize::from(local) == 1,
            "specify_local_or_factory",
        )?;
        a.local = local;
        if !local {
            a.factory = Some(choices.remove(0));
        }
    }
    if a.local {
        require(a.ssh_config.is_none(), "local_has_no_ssh")?;
        let home = local_home()?;
        let mut cli = format!("{}/bin/millwright", ctx.root);
        if fs::metadata(&cli).is_err() {
            cli = format!("{}/target/release/millwright", ctx.root);
        }
        let mut t = Map::new();
        t.insert("name".into(), json!("local"));
        t.insert("home".into(), json!(home));
        t.insert("cli".into(), json!(cli));
        return Ok((t, Vec::new()));
    }
    let factory = a.factory.clone().unwrap_or_default();
    require(valid(NAME, &factory), "invalid_factory_name")?;
    let path = base.join(&factory);
    ci::private(&path)?;
    let c = validate(&read(&path.join("factory.json"))?)?;
    let receipt = read(&path.join("deployment.json"))?;
    if !receipt.is_object() {
        return Err(Fail::Other);
    }
    require(
        ci::same(get(&receipt, "config"), &json!(sha(&encode(&c))))
            && ci::same(get(&receipt, "name"), &json!(factory))
            && valid_value("[a-f0-9]{32}", get(&receipt, "controller")),
        "run_factory_status",
    )?;
    let (ssh, alias) = connection(&path, &c, a.ssh_config.as_deref())?;
    let cli = if c["provider"] == "ssh" {
        let prefix = c["prefix"].as_str().ok_or(Fail::Other)?;
        format!("{prefix}/current/bin/millwright")
    } else {
        "/usr/local/bin/millwright".into()
    };
    let mut t = Map::new();
    t.insert("name".into(), json!(factory));
    t.insert("controller".into(), receipt["controller"].clone());
    t.insert("cli".into(), json!(cli));
    t.insert(
        "home".into(),
        c.get("home")
            .cloned()
            .unwrap_or(json!("/srv/millwright/home")),
    );
    let Some(alias) = alias.as_str() else {
        // A list element that is not a string is a TypeError in `subprocess`.
        return Err(Fail::Other);
    };
    let mut transport = ssh;
    transport.extend(["-T".into(), "-oServerAliveInterval=15".into(), alias.into()]);
    Ok((t, transport))
}

/// `subprocess.run(cmd, capture_output=True, timeout=..., stdin=...)` through
/// `factory_common.run`: standard output, or `Invalid(error)` for an OSError, a timeout or a
/// failed exit.
fn run(mut cmd: Command, error: &str, stdin: Stdio, timeout: Duration) -> R<Vec<u8>> {
    let fail = || Fail::Invalid(error.to_string());
    let deadline = Instant::now() + timeout;
    cmd.stdin(stdin)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = cmd.spawn().map_err(|_| fail())?;
    let mut stdout = child.stdout.take().unwrap();
    let mut stderr = child.stderr.take().unwrap();
    let out = std::thread::spawn(move || {
        let mut v = Vec::new();
        let _ = stdout.read_to_end(&mut v);
        v
    });
    std::thread::spawn(move || {
        let mut v = Vec::new();
        let _ = stderr.read_to_end(&mut v);
    });
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let out = out.join().unwrap_or_default();
                return if status.code() == Some(0) {
                    Ok(out)
                } else {
                    Err(fail())
                };
            }
            Ok(None) if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(fail());
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(5)),
            Err(_) => return Err(fail()),
        }
    }
}

/// `git(path, *args, github=...)`: Git with no operator configuration, hooks or prompts.
fn git(path: &str, args: &[&str], github: bool) -> R<String> {
    let os_path = std::env::var_os("PATH").ok_or(Fail::Other)?;
    let mut cmd = Command::new("git");
    cmd.env_clear()
        .env("PATH", &os_path)
        .env("HOME", "/nonexistent")
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_ALLOW_PROTOCOL", if github { "https" } else { "file" })
        .env("GIT_NO_LAZY_FETCH", "1")
        .env("GIT_OPTIONAL_LOCKS", "0")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_NO_REPLACE_OBJECTS", "1")
        .env("LC_ALL", "C");
    cmd.args([
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "maintenance.auto=false",
    ]);
    if github {
        for k in ["HOME", "GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN"] {
            if let Some(v) = std::env::var_os(k) {
                cmd.env(k, v);
            }
        }
        cmd.env("GH_HOST", "github.com")
            .env("GH_PROMPT_DISABLED", "1")
            .env("GH_NO_UPDATE_NOTIFIER", "1");
        cmd.args([
            "-c",
            "credential.helper=",
            "-c",
            "credential.https://github.com.helper=!gh auth git-credential",
            "-c",
            "http.followRedirects=false",
            "-c",
            "fetch.fsckObjects=true",
        ]);
    }
    cmd.arg("-C").arg(path).args(args);
    let out = run(
        cmd,
        "source_unavailable",
        Stdio::inherit(),
        Duration::from_secs(600),
    )?;
    let text = String::from_utf8(out).map_err(|_| Fail::Other)?;
    Ok(text.trim_matches(char::is_whitespace).to_string())
}

/// `github_name(value)`.
fn github_name(value: &str) -> String {
    let v = value
        .strip_prefix("https://github.com/")
        .or_else(|| value.strip_prefix("github.com/"))
        .unwrap_or(value);
    let v = v.strip_suffix('/').unwrap_or(v);
    v.strip_suffix(".git").unwrap_or(v).to_string()
}

fn branch_ok(branch: &str) -> bool {
    valid(BRANCH, branch)
        && !branch.ends_with('/')
        && !branch.ends_with('.')
        && !branch.ends_with(".lock")
        && !branch.contains("//")
        && !branch.contains("/.")
}

fn local_source(value: &str) -> bool {
    ["/", "./", "../", "~/"]
        .iter()
        .any(|p| value.starts_with(p))
}

/// `sources(a)`: the project and its repositories, each pinned to a commit.
fn sources(a: &Args) -> R<(String, Map<String, Value>)> {
    let mut entries = a.sources.clone();
    let mut root_name = None;
    if let Some(workspace) = &a.workspace {
        let root = resolve_strict(workspace)?;
        require(
            entries.is_empty() && Path::new(&root).is_dir(),
            "use_workspace_or_explicit_sources",
        )?;
        let mut found = Vec::new();
        for entry in fs::read_dir(&root).map_err(|_| Fail::Other)? {
            let p = entry.map_err(|_| Fail::Other)?.path();
            let text = utf8(&p)?;
            let name = name_of(&text);
            if !name.starts_with('.') && p.is_dir() && !p.is_symlink() && p.join(".git").exists() {
                found.push((name, text));
            }
        }
        found.sort();
        entries = found.into_iter().map(|(_, t)| t).collect();
        root_name = Some(name_of(&root));
    }
    require(
        !entries.is_empty() && entries.len() <= 64,
        "select_one_to_64_repositories",
    )?;
    let mut repos = Map::new();
    for item in &entries {
        let (mut name, mut value) = match item.split_once('=') {
            Some((n, v)) => (n.to_string(), v.to_string()),
            None => (String::new(), item.clone()),
        };
        if !item.contains('=') || local_source(item) {
            name = String::new();
            value = item.clone();
        }
        let local = local_source(&value);
        let branch;
        let mut spec;
        if local {
            let expanded = if value.starts_with("~/") {
                expanduser(&norm(&value))?
            } else {
                value.clone()
            };
            let path = resolve_strict(&expanded)?;
            require(
                Path::new(&path).is_dir()
                    && git(&path, &["rev-parse", "--show-prefix"], false)?.is_empty(),
                "repository_root_required",
            )?;
            branch = match a.branch.as_deref().filter(|b| !b.is_empty()) {
                Some(b) => b.to_string(),
                None => git(&path, &["symbolic-ref", "--short", "HEAD"], false)?,
            };
            if name.is_empty() {
                let base = name_of(&path);
                name = base.strip_suffix(".git").unwrap_or(&base).to_string();
            }
            spec = Map::new();
            spec.insert("path".into(), json!(path));
        } else {
            let Value::Object(found) = github::resolve(&github_name(&value))? else {
                return Err(Fail::Other);
            };
            spec = found;
            branch = match a.branch.as_deref().filter(|b| !b.is_empty()) {
                Some(b) => b.to_string(),
                None => spec
                    .shift_remove("branch")
                    .and_then(|b| b.as_str().map(str::to_string))
                    .unwrap_or_default(),
            };
            if name.is_empty() {
                name = spec["repo"]
                    .as_str()
                    .and_then(|r| r.split('/').nth(1))
                    .unwrap_or_default()
                    .to_string();
            }
        }
        let lower = name.to_lowercase();
        require(
            valid(ID, &name) && !repos.keys().any(|n| n.to_lowercase() == lower),
            "invalid_or_duplicate_repo_name",
        )?;
        require(branch_ok(&branch), "invalid_branch")?;
        let reference = format!("refs/heads/{branch}");
        let pin = if local {
            let path = spec["path"].as_str().unwrap().to_string();
            git(
                &path,
                &[
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    &format!("{reference}^{{commit}}"),
                ],
                false,
            )?
        } else {
            let url = spec["url"].as_str().unwrap_or_default().to_string();
            let tip = git(
                "/",
                &["ls-remote", "--exit-code", "--refs", &url, &reference],
                true,
            )?;
            let tip: Vec<&str> = tip
                .split(char::is_whitespace)
                .filter(|w| !w.is_empty())
                .collect();
            require(tip.len() == 2 && tip[1] == reference, "unconfirmed_branch")?;
            tip[0].to_string()
        };
        require(valid("[0-9a-f]{40}|[0-9a-f]{64}", &pin), "invalid_commit")?;
        spec.insert("branch".into(), json!(branch));
        spec.insert("commit".into(), json!(pin));
        repos.insert(name, Value::Object(spec));
    }
    let project = match a.project.as_deref().filter(|p| !p.is_empty()) {
        Some(p) => p.to_string(),
        None => match root_name {
            Some(r) => r,
            None => repos.keys().next().cloned().unwrap_or_default(),
        },
    };
    require(valid(ID, &project), "invalid_project")?;
    Ok((project, repos))
}

/// `packet(folder, repos, assets)`: the Git bundles and inventory the host applies, as one
/// stream. Keeps the operator's Git configuration, credentials, hooks, untracked files and other
/// refs off the wire.
fn packet(folder: &Path, repos: &Map<String, Value>, assets: &Value) -> R<fs::File> {
    let folder_text = utf8(folder)?;
    let mut names: Vec<&String> = repos.keys().collect();
    names.sort();
    let files: Vec<&str> = enroll_inventory::FILES.iter().map(|(f, _)| *f).collect();
    let mut manifests = Vec::new();
    let mut bundles = Vec::new();
    for name in names {
        let spec = &repos[name];
        let branch = at(spec, "branch")?.as_str().ok_or(Fail::Other)?;
        let commit = at(spec, "commit")?.as_str().ok_or(Fail::Other)?;
        let reference = format!("refs/heads/{branch}");
        let tree = if let Some(url) = spec.get("url") {
            let tree = format!("{folder_text}/{name}.git");
            let url = url.as_str().ok_or(Fail::Other)?;
            git(
                &folder_text,
                &[
                    "clone",
                    "--bare",
                    "--single-branch",
                    "--no-tags",
                    "--branch",
                    branch,
                    "--",
                    url,
                    &tree,
                ],
                true,
            )?;
            tree
        } else {
            at(spec, "path")?.as_str().ok_or(Fail::Other)?.to_string()
        };
        let bundle = format!("{folder_text}/{name}.bundle");
        git(&tree, &["bundle", "create", &bundle, &reference], false)?;
        require(
            git(&folder_text, &["bundle", "list-heads", &bundle], false)?
                == format!("{commit} {reference}"),
            "source_changed",
        )?;
        let preserved = match assets.get(name.as_str()) {
            None | Some(Value::Null) => None,
            Some(Value::Object(m)) => Some(m),
            Some(_) => return Err(Fail::Python("assets_shape")),
        };
        let (_, manifest, _) = quality_git::snapshot(&tree, commit, Some(&files), preserved)?;
        manifests.push((name.clone(), manifest));
        bundles.push((name.clone(), bundle));
    }
    let graph = enroll_inventory::relationships(&manifests);
    let mut stream = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(true)
        .open(folder.join("transfer"))
        .map_err(|_| Fail::Other)?;
    let mut sizes = Vec::new();
    for (n, f) in &bundles {
        let size = fs::metadata(f).map_err(|_| Fail::Other)?.len();
        sizes.push(json!([n, size]));
    }
    let header = encode(&json!({"graph": graph, "assets": assets, "bundles": sizes}));
    require(header.len() < 1 << 20, "transfer_header_too_large")?;
    stream.write_all(&header).map_err(|_| Fail::Other)?;
    stream.write_all(b"\n").map_err(|_| Fail::Other)?;
    for (_, bundle) in &bundles {
        let mut reader = fs::File::open(bundle).map_err(|_| Fail::Other)?;
        std::io::copy(&mut reader, &mut stream).map_err(|_| Fail::Other)?;
        fs::remove_file(bundle).map_err(|_| Fail::Other)?;
    }
    stream.flush().map_err(|_| Fail::Other)?;
    stream.rewind().map_err(|_| Fail::Other)?;
    Ok(stream)
}

/// `shlex.quote(s)`.
fn quote(s: &str) -> String {
    if s.is_empty() {
        return "''".into();
    }
    let safe = |c: char| c.is_ascii_alphanumeric() || "_@%+=:,./-".contains(c);
    if s.chars().all(safe) {
        return s.to_string();
    }
    format!("'{}'", s.replace('\'', "'\"'\"'"))
}

/// `host(target, transport, mode, project, repos, stream, issue_ownership, recovery)`: the host's
/// result as Python reads it.
#[allow(clippy::too_many_arguments)]
fn host(
    ctx: &Ctx,
    target: &Map<String, Value>,
    transport: &[String],
    mode: &str,
    project: &str,
    repos: &Map<String, Value>,
    stream: Option<&fs::File>,
    issue_ownership: Option<&Value>,
    recovery: Option<Value>,
) -> R<J> {
    let place = Place {
        ctx,
        target,
        transport,
    };
    host_with(
        &place,
        mode,
        project,
        repos,
        stream,
        issue_ownership,
        recovery,
        Map::new(),
    )
}

/// Where the host script runs.
struct Place<'a> {
    ctx: &'a Ctx,
    target: &'a Map<String, Value>,
    transport: &'a [String],
}

/// `host(..., **more)`: the payload also holds `more`.
#[allow(clippy::too_many_arguments)]
fn host_with(
    place: &Place,
    mode: &str,
    project: &str,
    repos: &Map<String, Value>,
    stream: Option<&fs::File>,
    issue_ownership: Option<&Value>,
    recovery: Option<Value>,
    more: Map<String, Value>,
) -> R<J> {
    let (ctx, target, transport) = (place.ctx, place.target, place.transport);
    let mut payload = json!({
        "target": target, "project": project, "repos": repos, "mode": mode,
        "issue_ownership": issue_ownership, "recovery": recovery,
    });
    payload.as_object_mut().unwrap().extend(more);
    let payload = encode(&payload);
    let payload = String::from_utf8(payload).map_err(|_| Fail::Other)?;
    let script = ctx.host_script();
    let cmd = if transport.is_empty() {
        let mut cmd = Command::new("python3");
        cmd.arg("-IB").arg(&script).arg(&payload);
        cmd
    } else {
        let text = fs::read(&script).map_err(|_| Fail::Other)?;
        let text = String::from_utf8(text).map_err(|_| Fail::Python("host_script_encoding"))?;
        let line = ["python3", "-IB", "-c", &text, &payload]
            .iter()
            .map(|s| quote(s))
            .collect::<Vec<_>>()
            .join(" ");
        let mut cmd = Command::new(&transport[0]);
        cmd.args(&transport[1..]).arg(line);
        cmd
    };
    let stdin = match stream {
        Some(f) => Stdio::from(f.try_clone().map_err(|_| Fail::Other)?),
        None => Stdio::null(),
    };
    if matches!(mode, "apply" | "recover" | "extend") {
        effect();
    }
    let raw = run(
        cmd,
        "enrollment_transport_failed",
        stdin,
        Duration::from_secs(1800),
    )?;
    let decoded = pyjson::decode(&raw).map_err(|_| Fail::Other)?;
    let data = pyjson::loads(&decoded.text, pyjson::Options::default()).map_err(|_| Fail::Other)?;
    if decoded.surrogates {
        return Err(exact_reply("host_reply_surrogate", Fail::Other));
    }
    if !pyj::is_dict(&data) {
        return Err(Fail::Other);
    }
    if !data.get("ok").is_some_and(pyj::truthy) {
        return Err(match data.get("reason") {
            None => Fail::Invalid("enrollment_failed".into()),
            Some(J::Str(r)) => match std::str::from_utf8(r) {
                Ok(r) => Fail::Invalid(r.to_string()),
                Err(_) => exact_reply("host_reason", Fail::Other),
            },
            // `str(reason)` of another value: the host sends only strings.
            Some(_) => exact_reply("host_reason", Fail::Other),
        });
    }
    let mut data = data;
    let J::Dict(pairs) = &mut data else {
        return Err(Fail::Other);
    };
    let at = pairs
        .iter()
        .rposition(|(k, _)| k == b"result")
        .ok_or(Fail::Other)?;
    Ok(std::mem::replace(&mut pairs[at].1, J::Null))
}

/// The host's reply to `inspect`, which changes nothing: the script reads what Rust cannot hold.
fn inspected(reply: J) -> R<Value> {
    pyj::exact(&reply).ok_or(Fail::Python("inexact_host_reply"))
}

/// `factory_common.issue_choices(project, selected, approval)`: an approval can replay either
/// reviewed answer without a second prompt or saved workstation state.
fn issue_choices(project: &str, selected: Option<Value>, approval: bool) -> R<Vec<Value>> {
    if let Some(selected) = selected {
        require(
            selected == "factory" || selected == "shared",
            "invalid_issue_ownership",
        )?;
        return Ok(vec![selected]);
    }
    if approval {
        return Ok(vec![json!("factory"), json!("shared")]);
    }
    // SAFETY: isatty has no preconditions.
    #[allow(unsafe_code)]
    let tty = unsafe { libc::isatty(0) == 1 && libc::isatty(2) == 1 };
    if tty {
        let mut err = std::io::stderr();
        let _ = write!(
            err,
            "Should the factory own issue triage for {project}?\n\
             Yes includes all GitHub issues. No shares triage using a label (default: millwright).\n\
             This only sets a preference for a future connection. [Y/n] "
        );
        let _ = err.flush();
        let mut line = Vec::new();
        let mut byte = [0u8; 1];
        let mut input = std::io::stdin().lock();
        while input.read(&mut byte).map_err(|_| Fail::Other)? == 1 {
            if byte[0] == b'\n' || byte[0] == b'\r' {
                line.push(b'\n');
                break;
            }
            line.push(byte[0]);
        }
        let answer = String::from_utf8(line).map_err(|_| Fail::Other)?;
        let word = answer.trim_matches(char::is_whitespace).to_lowercase();
        require(
            !answer.is_empty() && ["", "yes", "y", "no", "n"].contains(&word.as_str()),
            "answer_yes_or_no",
        )?;
        if word == "no" || word == "n" {
            return Ok(vec![json!("shared")]);
        }
    }
    Ok(vec![json!("factory")])
}

/// What `enroll` returns: a value Rust holds, or the host's reply as it came.
enum Out {
    V(Value),
    J(J),
}

/// `enroll.extend(a, base)`: preview or add one repository to an existing project.
fn extend(ctx: &Ctx, a: &mut Args, base: &Path) -> R<Out> {
    require(
        a.project.as_deref().is_some_and(|p| valid(ID, p))
            && a.sources.len() == 1
            && !(a.workspace.is_some()
                || a.issue_ownership.is_some()
                || a.preserve_assets.is_some()
                || a.recover_references
                || a.create_private),
        "add_requires_project_and_one_repository",
    )?;
    let (mut target, transport) = destination(ctx, a, base)?;
    let (project, repos) = sources(a)?;
    let policy = match &a.policy {
        Some(path) => Some(read(Path::new(&norm(path)))?),
        None => None,
    };
    require(
        policy.as_ref().is_none_or(Value::is_object),
        "invalid_policy",
    )?;
    let more = |extra: Vec<(&str, Value)>| {
        let mut m = Map::new();
        m.insert("policy".into(), policy.clone().unwrap_or(Value::Null));
        for (k, v) in extra {
            m.insert(k.into(), v);
        }
        m
    };
    let reply = host_with(
        &Place {
            ctx,
            target: &target,
            transport: &transport,
        },
        "inspect-extend",
        &project,
        &repos,
        None,
        None,
        None,
        more(vec![]),
    )?;
    let Value::Object(mut observed) = inspected(reply)? else {
        return Err(Fail::Other);
    };
    let others = observed.shift_remove("others").unwrap_or(json!({}));
    if a.check {
        return Ok(Out::V(Value::Object(observed)));
    }
    target.insert(
        "controller".into(),
        observed.get("controller").cloned().ok_or(Fail::Other)?,
    );
    let mut plan = Map::new();
    plan.insert("schema".into(), json!(1));
    plan.insert("target".into(), Value::Object(target.clone()));
    plan.insert("project".into(), json!(project));
    plan.insert("add".into(), Value::Object(repos.clone()));
    plan.insert("host_sha256".into(), json!(ctx.host_sha()?));
    plan.insert(
        "effect".into(),
        json!(concat!(
            "Add a private checkout, a Git mirror and the inventory of this repository. No ",
            "publishing grants. A repository that would stop every ticket is refused, and then ",
            "nothing of it stays."
        )),
    );
    if let Some(policy) = &policy {
        plan.insert("policy".into(), policy.clone());
    }
    let state = observed.get("state").ok_or(Fail::Other)?.clone();
    // A replay comes after the fact, when these no longer say anything.
    let shown = if state == "new" {
        let mut m = Map::new();
        for k in ["open", "by_hand", "releases"] {
            m.insert(k.into(), observed.get(k).cloned().ok_or(Fail::Other)?);
        }
        Some(Value::Object(m))
    } else {
        None
    };
    if let Some(shown) = &shown {
        plan.insert("approved".into(), shown.clone());
    }
    let digest = sha(&encode(&Value::Object(plan.clone())));
    let Some(approve) = a.approve.clone() else {
        let mut out = Map::new();
        if state != "enrolled" {
            let Value::Object(others) = &others else {
                return Err(Fail::Python("enroll_others_shape"));
            };
            let first = repos.keys().next().ok_or(Fail::Other)?;
            out.insert(
                "placement".into(),
                placement::advise(first, &repos, others)?,
            );
        }
        out.insert("plan".into(), Value::Object(plan));
        out.insert("observed".into(), Value::Object(observed));
        out.insert("plan_sha256".into(), json!(digest));
        return Ok(Out::V(Value::Object(out)));
    };
    if state == "enrolled" {
        // The controller has exactly this source, so an approval has nothing left to do.
        observed.insert("replayed".into(), json!(true));
        return Ok(Out::V(Value::Object(observed)));
    }
    require(approve == digest, "approval_mismatch")?;
    let tmp = TempDir::new(base)?;
    let stream = packet(&tmp.0, &repos, &json!({}))?;
    let result = host_with(
        &Place {
            ctx,
            target: &target,
            transport: &transport,
        },
        "extend",
        &project,
        &repos,
        Some(&stream),
        None,
        None,
        more(vec![("approved", shown.unwrap_or(Value::Null))]),
    )?;
    drop(stream);
    drop(tmp);
    if !pyj::is_dict(&result) {
        return Err(Fail::Other);
    }
    if *result.get("state").ok_or(Fail::Other)? == pyj::s("refused") {
        let mut found = Map::new();
        for k in ["stops", "count", "effect"] {
            let v = result.get(k).ok_or(Fail::Other)?;
            found.insert(k.into(), pyj::exact(v).ok_or(Fail::Other)?);
        }
        return Err(Fail::Stops(found));
    }
    Ok(Out::J(result))
}

fn enroll(ctx: &Ctx, a: &mut Args) -> R<Out> {
    let given = |s: &Option<String>| s.as_deref().is_some_and(|s| !s.is_empty());
    if a.branch_rules {
        require(
            a.sources.len() == 1
                && !(a.workspace.is_some()
                    || given(&a.project)
                    || given(&a.factory)
                    || a.local
                    || a.ssh_config.is_some()
                    || given(&a.branch)
                    || a.preserve_assets.is_some()
                    || a.recover_references
                    || a.issue_ownership.is_some()
                    || a.approve_create.is_some()),
            "rules_require_one_github_repo",
        )?;
        let (name, url) = a.sources[0].split_once('=').unwrap_or(("", ""));
        require(
            a.sources[0].contains('=')
                && valid(ID, name)
                && !url.starts_with('.')
                && !url.starts_with('/')
                && !url.starts_with('~'),
            "rules_require_one_github_repo",
        )?;
        let result = github::branch_rules(&github_name(url))?;
        let mut rules = Map::new();
        rules.insert(name.to_string(), result["rules"].clone());
        let mut out = Map::new();
        out.insert("component".into(), json!(name));
        out.insert("repository".into(), result["repository"].clone());
        out.insert("heads".into(), result["heads"].clone());
        out.insert("rules".into(), Value::Object(rules));
        out.insert("authorized".into(), json!(false));
        return Ok(Out::V(Value::Object(out)));
    }
    let base = ci::directory()?;
    if a.add {
        return extend(ctx, a, &base);
    }
    // `type=Path`: even an empty value is a path, and a path is true.
    require(a.policy.is_none(), "policy_requires_add")?;
    require(
        a.create_private || a.approve_create.is_none(),
        "creation_requires_create_private",
    )?;
    if a.recover_references {
        let project = a.project.clone().unwrap_or_default();
        require(
            a.project.is_some()
                && valid(ID, &project)
                && !(!a.sources.is_empty()
                    || a.workspace.is_some()
                    || given(&a.branch)
                    || a.issue_ownership.is_some()
                    || a.preserve_assets.is_some()
                    || a.create_private),
            "reference_recovery_requires_project_only",
        )?;
        let (target, transport) = destination(ctx, a, &base)?;
        let recovery =
            json!({"approve": a.approve, "check": a.check, "host_sha256": ctx.host_sha()?});
        let reply = host(
            ctx,
            &target,
            &transport,
            "recover",
            &project,
            &Map::new(),
            None,
            None,
            Some(recovery),
        )?;
        return Ok(Out::J(reply));
    }
    if a.create_private {
        let first = a.sources.first().cloned().unwrap_or_default();
        require(
            a.sources.len() == 1
                && !(a.workspace.is_some()
                    || given(&a.branch)
                    || given(&a.project)
                    || given(&a.factory)
                    || a.local
                    || a.ssh_config.is_some()
                    || a.issue_ownership.is_some()
                    || a.preserve_assets.is_some())
                && !first.starts_with('.')
                && !first.starts_with('/')
                && !first.starts_with('~'),
            "creation_requires_one_github_repo",
        )?;
        return github::create(&base, &github_name(&first), a.approve_create.as_deref())
            .map(Out::V);
    }
    let (mut target, transport) = destination(ctx, a, &base)?;
    let (project, mut repos) = sources(a)?;
    let mut assets = json!({});
    if let Some(path) = &a.preserve_assets {
        assets = read(Path::new(&norm(path)))?;
        quality_assets::validate(&assets, &Value::Object(repos.clone()))?;
        let Value::Object(summary) = quality_assets::summary(&assets)? else {
            return Err(Fail::Other);
        };
        for (name, summary) in summary {
            let Some(Value::Object(repo)) = repos.get_mut(&name) else {
                return Err(Fail::Other);
            };
            repo.insert("preserved_assets".into(), summary);
        }
    }
    let Value::Object(mut observed) = inspected(host(
        ctx, &target, &transport, "inspect", &project, &repos, None, None, None,
    )?)?
    else {
        return Err(Fail::Other);
    };
    let others = observed.shift_remove("others").unwrap_or(json!({}));
    let saved = observed
        .get("issue_ownership")
        .cloned()
        .unwrap_or(Value::Null);
    require(
        !truthy(&saved)
            || a.issue_ownership.is_none()
            || saved.as_str() == a.issue_ownership.as_deref(),
        "ownership_mismatch",
    )?;
    if a.check {
        return Ok(Out::V(Value::Object(observed)));
    }
    target.insert(
        "controller".into(),
        observed.get("controller").cloned().ok_or(Fail::Other)?,
    );
    let mut plan = Map::new();
    plan.insert("schema".into(), json!(1));
    plan.insert("target".into(), Value::Object(target.clone()));
    plan.insert("project".into(), json!(project));
    plan.insert("repositories".into(), Value::Object(repos.clone()));
    plan.insert("host_sha256".into(), json!(ctx.host_sha()?));
    let mut effect_text = EFFECT.to_string();
    if truthy(&assets) {
        effect_text
            .push_str(" Archives stay in Git only. Reduced check inputs cannot be deployed.");
    }
    plan.insert("effect".into(), json!(effect_text));
    let selected = if truthy(&saved) {
        Some(saved)
    } else {
        a.issue_ownership.clone().map(Value::String)
    };
    for ownership in issue_choices(&project, selected, a.approve.is_some())? {
        plan.insert("issue_ownership".into(), ownership.clone());
        let digest = sha(&encode(&Value::Object(plan.clone())));
        let Some(approve) = &a.approve else {
            let Value::Object(others) = &others else {
                return Err(Fail::Python("enroll_others_shape"));
            };
            let mut out = Map::new();
            out.insert(
                "placement".into(),
                placement::advise(&project, &repos, others)?,
            );
            out.insert("plan".into(), Value::Object(plan));
            out.insert("observed".into(), Value::Object(observed));
            out.insert("plan_sha256".into(), json!(digest));
            return Ok(Out::V(Value::Object(out)));
        };
        if observed.get("state").ok_or(Fail::Other)? == "enrolled" {
            // A local bootstrap preview has no controller UUID. Permit only an exact readback.
            let bootstrap = || {
                let mut t = target.clone();
                t.insert("controller".into(), Value::Null);
                let mut p = plan.clone();
                p.insert("target".into(), Value::Object(t));
                sha(&encode(&Value::Object(p)))
            };
            if *approve == digest || a.local && *approve == bootstrap() {
                let mut out = observed.clone();
                out.insert("replayed".into(), json!(true));
                return Ok(Out::V(Value::Object(out)));
            }
        } else if *approve == digest {
            let tmp = TempDir::new(&base)?;
            let stream = packet(&tmp.0, &repos, &assets)?;
            let reply = host(
                ctx,
                &target,
                &transport,
                "apply",
                &project,
                &repos,
                Some(&stream),
                Some(&ownership),
                None,
            )?;
            drop(stream);
            drop(tmp);
            return Ok(Out::J(reply));
        }
    }
    let _ = &mut repos;
    Err(Fail::Invalid("approval_mismatch".into()))
}

/// `tempfile.TemporaryDirectory(dir=base)`: a private folder removed with what it holds.
struct TempDir(PathBuf);

impl TempDir {
    fn new(base: &Path) -> R<TempDir> {
        use std::os::unix::fs::DirBuilderExt;
        for n in 0..100u32 {
            let nanos = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.subsec_nanos())
                .unwrap_or(0);
            let path = base.join(format!(
                "tmp{:08x}",
                nanos ^ std::process::id().rotate_left(n)
            ));
            match fs::DirBuilder::new().mode(0o700).create(&path) {
                Ok(()) => return Ok(TempDir(path)),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(_) => return Err(Fail::Other),
            }
        }
        Err(Fail::Other)
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// `millwright enroll ...`: the exit status, or why the script must run instead (nothing has had
/// an effect then).
pub fn main(root: &Path, argv: &[String]) -> Result<u8, &'static str> {
    // SAFETY: umask has no preconditions.
    #[allow(unsafe_code)]
    unsafe {
        libc::umask(0o077);
    }
    let p = parser();
    let v = match p.parse(argv) {
        Ok(Parsed::Help(h)) => {
            print!("{h}");
            return Ok(0);
        }
        Ok(Parsed::Values(v)) => v,
        Err(_) => {
            return Ok(
                crate::evidence::usage_error(&p, "the arguments are invalid; see --help") as u8,
            );
        }
    };
    let text = |k: &str| Parsed::text(&v, k);
    let mut a = Args {
        sources: Parsed::list(&v, "sources"),
        workspace: text("workspace"),
        project: text("project"),
        branch: text("branch"),
        add: Parsed::flag(&v, "add"),
        policy: text("policy"),
        recover_references: Parsed::flag(&v, "recover_references"),
        preserve_assets: text("preserve_assets"),
        issue_ownership: text("issue_ownership"),
        factory: text("factory"),
        local: Parsed::flag(&v, "local"),
        ssh_config: text("ssh_config"),
        approve: text("approve"),
        check: Parsed::flag(&v, "check"),
        branch_rules: Parsed::flag(&v, "branch_rules"),
        create_private: Parsed::flag(&v, "create_private"),
        approve_create: text("approve_create"),
    };
    let scripts = realpath(&format!("{}/scripts", root.to_string_lossy()));
    let ctx = Ctx {
        root: match scripts.rfind('/') {
            Some(0) => "/".into(),
            Some(i) => scripts[..i].to_string(),
            None => scripts.clone(),
        },
    };
    let reason = match enroll(&ctx, &mut a) {
        Ok(Out::V(result)) => {
            let out = json!({"schema": 1, "ok": true, "result": result});
            let o = Dumps {
                indent: Some(2),
                ..Dumps::default()
            };
            println!("{}", py::dumps(&out, &o));
            return Ok(0);
        }
        Ok(Out::J(result)) => {
            let out = J::Dict(vec![
                (b"schema".to_vec(), pyj::int(1)),
                (b"ok".to_vec(), J::Bool(true)),
                (b"result".to_vec(), result),
            ]);
            println!("{}", pyj::dumps_indent(&out));
            return Ok(0);
        }
        Err(Fail::Python(why)) => return Err(why),
        Err(Fail::Invalid(r) | Fail::Code(r)) => (r, Map::new()),
        Err(Fail::Stops(found)) => ("would_stop_every_ticket".into(), found),
        Err(Fail::Other) => ("operator_input_or_transport_error".into(), Map::new()),
    };
    let (reason, found) = reason;
    let mut out = json!({"schema": 1, "ok": false, "reason": reason});
    out.as_object_mut().unwrap().extend(found);
    println!("{}", py::dumps(&out, &Dumps::default()));
    Ok(2)
}

#[cfg(test)]
mod tests {
    /// `shlex.quote` on CPython 3.14. The host script and payload hold no quote today, so the
    /// differential cannot reach the escaping.
    #[test]
    fn quotes_as_shlex_does() {
        for (s, want) in [
            ("", "''"),
            ("abc", "abc"),
            ("a b", "'a b'"),
            ("it's", "'it'\"'\"'s'"),
            ("'", "''\"'\"''"),
            ("x'y'z", "'x'\"'\"'y'\"'\"'z'"),
            ("\u{e9}", "'\u{e9}'"),
            ("a=b,c:d@e%f+g/h.i-j_k", "a=b,c:d@e%f+g/h.i-j_k"),
            ("$HOME", "'$HOME'"),
            ("a\nb", "'a\nb'"),
        ] {
            assert_eq!(super::quote(s), want, "{s:?}");
        }
    }
}
