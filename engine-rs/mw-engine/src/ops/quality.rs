//! `engine/quality.py`: project-owned quality controls, pinned baselines and evidence-bound
//! retirement. Owner of the `QUALITY` operations.
//!
//! Calls that are not in Rust yet are `pending(...)` where they occur.
//!
//! `evaluator` binds every result to `sys.version` of the interpreter serving the engine. Rust asks
//! the same `python3` that runs the Python pack (`quality_packs`) for it once per process; without
//! one the request goes to Python before any effect.
//!
//! `scan` takes the projected `{path: bytes}` body of the `files` Python passes (Python reads only
//! the bytes of each `(_, bytes)` pair). Timings use a monotonic clock like `time.perf_counter`.

use super::Owner;
use super::quality_git;
use super::quality_learning as learning;
use super::quality_native::{self as native, Body};
use super::quality_packs as packs;
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Map, Value, json};
use std::collections::BTreeMap;
use std::path::Path;
use std::sync::OnceLock;
use std::time::Instant;

pub const OWNER: Owner = Owner {
    module: "quality",
    ops: &[
        "guidance.selection",
        "guidance.audit",
        "quality.inventory",
        "quality.packs",
        "quality.prove",
        "quality.scan",
        "quality.review",
        "quality.evaluate",
        "quality.retire",
        "quality.restore",
    ],
    calls: &[],
    handle,
};

fn obj(v: Value) -> Map<String, Value> {
    match v {
        Value::Object(m) => m,
        _ => Map::new(),
    }
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn text(v: &Value) -> Result<&str, Error> {
    v.as_str()
        .ok_or_else(|| Error::new(FALLBACK, "non-text value where Python expects text"))
}

/// `sys.version` of the interpreter that runs the Python pack (see the module header).
pub(crate) fn sys_version() -> Result<String, Error> {
    static VERSION: OnceLock<Option<String>> = OnceLock::new();
    VERSION
        .get_or_init(|| {
            let python = packs::which("python3")
                .map_or_else(|| "python3".into(), |p| p.to_string_lossy().into_owned());
            let out = std::process::Command::new(python)
                .args([
                    "-I",
                    "-S",
                    "-B",
                    "-c",
                    "import sys;sys.stdout.write(sys.version)",
                ])
                .env_clear()
                .stdin(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .output()
                .ok()?;
            if !out.status.success() {
                return None;
            }
            String::from_utf8(out.stdout).ok()
        })
        .clone()
        .ok_or_else(|| Error::new(FALLBACK, "no python3 to report sys.version"))
}

fn os_err(e: &std::io::Error) -> Error {
    py::value::os_error(e)
}

/// `evaluator(active)`: the digest of the analyzers' sources, tools and interpreter.
pub fn evaluator(root: &Path, active: &[Value]) -> Result<Value, Error> {
    let here = root.join("engine");
    let mut sources = Map::new();
    let entries = std::fs::read_dir(&here).map_err(|e| os_err(&e))?;
    for entry in entries {
        let entry = entry.map_err(|e| os_err(&e))?;
        let name = entry.file_name();
        let Some(name) = name.to_str() else {
            return Err(Error::new(FALLBACK, "engine file name is not UTF-8"));
        };
        // `here.glob("quality*.*")`, case-sensitive as on every POSIX system.
        let Some(rest) = name.strip_prefix("quality") else {
            continue;
        };
        if !rest.contains('.') {
            continue;
        }
        let path = entry.path();
        if !std::fs::metadata(&path).is_ok_and(|m| m.is_file()) {
            continue;
        }
        let bytes = std::fs::read(&path).map_err(|e| os_err(&e))?;
        sources.insert(name.to_string(), json!(mw_core::sha256_hex(&bytes)));
    }
    for (pack, binary) in [("react", "node"), ("ruby", "ruby")] {
        if active.iter().any(|a| py::eq(a, &json!(pack))) {
            let path = packs::which(binary);
            require(path.is_some(), "pack_unavailable", binary)?;
            let path = path.unwrap_or_default();
            let stat = std::fs::metadata(&path).map_err(|e| os_err(&e))?;
            let resolved = std::fs::canonicalize(&path).unwrap_or_else(|_| path.clone());
            use std::os::unix::fs::MetadataExt;
            let mtime_ns = i128::from(stat.mtime()) * 1_000_000_000 + i128::from(stat.mtime_nsec());
            let mtime_ns = i64::try_from(mtime_ns)
                .map_err(|_| Error::new(FALLBACK, "modification time beyond 64 bits"))?;
            let Some(resolved) = resolved.to_str() else {
                return Err(Error::new(FALLBACK, "tool path is not UTF-8"));
            };
            sources.insert(binary.into(), json!([resolved, stat.len(), mtime_ns]));
        }
    }
    if active.iter().any(|a| py::eq(a, &json!("react"))) {
        let babel = root.join("node_modules/@babel/parser/lib/index.js");
        require(babel.is_file(), "pack_unavailable", "Babel parser")?;
        let bytes = std::fs::read(&babel).map_err(|e| os_err(&e))?;
        sources.insert("babel".into(), json!(mw_core::sha256_hex(&bytes)));
    }
    Ok(json!(hash(&json!([sources, sys_version()?]))?))
}

/// `_owners(q)`: enumerate only configured rules without starting any analyzer.
pub fn owners(q: &Value) -> Result<Map<String, Value>, Error> {
    let mut out = Map::new();
    let empty = json!([]);
    for pack in py::iterate(py::get_default(q, "packs", &empty)?)? {
        let prefix = match pack.as_str() {
            Some("python") => "py.",
            Some("react") => "ui.",
            Some("ruby") => "rb.",
            _ => {
                py::value::hashable(&pack)?;
                return Err(Error::raised("KeyError"));
            }
        };
        for (rule, _, _) in packs::RULES {
            if rule.starts_with(prefix) {
                out.insert((*rule).into(), pack.clone());
            }
        }
    }
    let none = json!({});
    let native = py::get_default(q, "native", &none)?;
    let Value::Object(native) = native else {
        return Err(Error::raised("AttributeError"));
    };
    for (name, adapter) in native {
        for rule in py::iterate(py::item(adapter, "cases")?)? {
            let rule = text(&rule)?.to_string();
            out.insert(rule, json!(format!("native:{name}")));
        }
    }
    Ok(out)
}

/// `_protected(rule, controls)`.
pub fn protected(rule: &Value, controls: &Value) -> Result<bool, Error> {
    let Value::String(r) = rule else {
        return Err(Error::raised("AttributeError"));
    };
    if r.ends_with(".syntax") {
        return Ok(true);
    }
    let empty = json!([]);
    py::within(py::get_default(controls, "protected", &empty)?, rule)
}

/// A list of distinct strings, as `validate` requires.
fn distinct_strings(v: &Value) -> bool {
    let Value::Array(items) = v else {
        return false;
    };
    let mut seen: Vec<&str> = Vec::new();
    for i in items {
        let Some(s) = i.as_str() else {
            return false;
        };
        seen.push(s);
    }
    seen.sort_unstable();
    seen.dedup();
    seen.len() == items.len()
}

fn hexdigest_tree(s: &str) -> bool {
    (s.len() == 40 || s.len() == 64)
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// `validate(policy)`.
pub fn validate(policy: &Value) -> Result<(), Error> {
    super::worker_policy::validate(policy)?;
    super::ticket_investigation::validate(policy)?;
    guidance_delivery_settings(policy)?;
    let none = json!({});
    let entries = py::get_default(policy, "non_client_entries", &none)?;
    let Value::Object(entries) = entries else {
        return Err(Error::new("invalid_client_inventory", ""));
    };
    for (key, review) in entries {
        let parts_ok = key.split('/').all(|part| !matches!(part, "" | "." | ".."));
        let review_ok = match review {
            Value::Object(r) => {
                r.len() == 2
                    && r.get("tree")
                        .and_then(Value::as_str)
                        .is_some_and(hexdigest_tree)
                    && r.get("reason").and_then(Value::as_str).is_some_and(|s| {
                        crate::pylib::printable::isprintable(s)
                            && !py::strip(s).is_empty()
                            && py::len(s) <= 500
                    })
            }
            _ => false,
        };
        require(
            crate::pylib::printable::isprintable(key)
                && key.matches('/').count() >= 2
                && parts_ok
                && crate::pylib::text::lower(key).ends_with("/index.html")
                && review_ok,
            "invalid_client_inventory",
            "",
        )?;
    }
    let q = py::get_default(policy, "quality", &none)?;
    require(
        q.is_object() && !py::within(policy, &json!("quality_retired"))?,
        "invalid_quality_policy",
        "",
    )?;
    let known = [
        "packs",
        "protected",
        "advisory",
        "trials",
        "native",
        "auto_retire",
    ];
    let keys_ok = q
        .as_object()
        .is_some_and(|m| m.keys().all(|k| known.contains(&k.as_str())));
    require(keys_ok, "unknown_quality_option", "")?;
    let empty = json!([]);
    for k in ["packs", "protected", "advisory", "auto_retire"] {
        require(
            distinct_strings(py::get_default(q, k, &empty)?),
            "invalid_quality_policy",
            "",
        )?;
    }
    let list = |k: &str| -> Vec<Value> {
        q.get(k)
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
    };
    require(
        list("packs").iter().all(|p| {
            packs::PACKS
                .iter()
                .any(|(name, _)| p.as_str() == Some(*name))
        }),
        "unsupported_pack",
        "",
    )?;
    let advisory = list("advisory");
    require(
        !list("protected").iter().any(|r| advisory.contains(r)),
        "protected_rule",
        "",
    )?;
    require(
        !advisory
            .iter()
            .any(|r| r.as_str().is_some_and(|s| s.ends_with(".syntax"))),
        "protected_rule",
        "",
    )?;
    native::validate(py::get_default(q, "native", &none)?, &packs::rules())?;
    let approved = list("auto_retire");
    for rule in &approved {
        require(!protected(rule, q)?, "protected_rule", "")?;
    }
    let owned = owners(q)?;
    require(
        approved
            .iter()
            .all(|r| r.as_str().is_some_and(|s| owned.contains_key(s)))
            && !approved.contains(&json!("*")),
        "unknown_rule",
        "",
    )?;
    let trials = py::get_default(q, "trials", &none)?;
    let trial_keys = [
        "required_cases",
        "min_holdout",
        "min_review_seconds",
        "max_loss_upper",
    ];
    require(
        trials
            .as_object()
            .is_some_and(|m| m.keys().all(|k| trial_keys.contains(&k.as_str()))),
        "invalid_trial_policy",
        "",
    )
}

/// `plan(p, read_only=...)`: the active controls bound to the policy and evaluator.
pub fn plan(root: &Path, p: &Value, read_only: bool) -> Result<Value, Error> {
    let policy_v = py::item(p, "policy")?;
    let none = json!({});
    let q = py::get_default(policy_v, "quality", &none)?;
    let empty = json!([]);
    let Value::Array(mut active) = py::get_default(q, "packs", &empty)?.clone() else {
        return Err(Error::raised("TypeError"));
    };
    let Value::Object(native) = py::get_default(q, "native", &none)? else {
        return Err(Error::new(FALLBACK, "native settings are not a dict"));
    };
    let mut names: Vec<&String> = native.keys().collect();
    names.sort();
    active.extend(names.into_iter().map(|n| json!(format!("native:{n}"))));
    let managed = py::truthy(py::item(p, "managed")?);
    let mut controls = json!({
        "packs": active.clone(),
        "mode": if managed { "greenfield" } else { "brownfield" },
    });
    if active.is_empty() {
        return Ok(controls);
    }
    let Value::Object(pm) = policy_v else {
        return Err(Error::raised("AttributeError"));
    };
    let unretired: Map<String, Value> = pm
        .iter()
        .filter(|(k, _)| *k != "quality_retired")
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    let one = json!(1);
    let revision = py::get_default(p, "quality_revision", &one)?;
    let policy = json!(hash(&json!([unretired, revision]))?);
    let engine = match evaluator(root, &active) {
        Ok(v) => v,
        Err(e) if e.code == FALLBACK => return Err(e),
        Err(e) => {
            let error = py::is_error(&e);
            if !(error || py::raised(&e, "OSError")) {
                return Err(e);
            }
            if !read_only || (error && e.code != "pack_unavailable") {
                return Err(e);
            }
            Value::Null
        }
    };
    let mut retired: Vec<String> = Vec::new();
    let Value::Object(entries) = py::get_default(policy_v, "quality_retired", &none)? else {
        return Err(Error::raised("AttributeError"));
    };
    for (rule, item) in entries {
        let rule_v = json!(rule);
        if py::truthy(&engine)
            && !protected(&rule_v, q)?
            && py::eq(py::item(item, "policy")?, &policy)
            && py::eq(py::item(item, "evaluator")?, &engine)
        {
            retired.push(rule.clone());
        }
    }
    retired.sort();
    let m = controls.as_object_mut().expect("dict");
    m.insert("policy".into(), policy);
    m.insert("evaluator".into(), engine);
    m.insert("shadow".into(), json!(retired));
    m.insert(
        "protected".into(),
        py::get_default(q, "protected", &empty)?.clone(),
    );
    m.insert(
        "advisory".into(),
        py::get_default(q, "advisory", &empty)?.clone(),
    );
    Ok(controls)
}

/// `collections.Counter` over string keys, in insertion order.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Counter(Vec<(String, i64)>, std::collections::HashMap<String, usize>);

impl Counter {
    pub fn get(&self, key: &str) -> i64 {
        self.1.get(key).map_or(0, |&i| self.0[i].1)
    }

    pub fn add(&mut self, key: &str, n: i64) {
        match self.1.get(key) {
            Some(&i) => self.0[i].1 += n,
            None => {
                self.1.insert(key.to_string(), self.0.len());
                self.0.push((key.to_string(), n));
            }
        }
    }

    /// `Counter(mapping)`: the counts as given.
    pub fn from_value(v: &Value) -> Result<Self, Error> {
        let Value::Object(m) = v else {
            return Err(Error::new(FALLBACK, "allowances are not a dict"));
        };
        let mut out = Counter::default();
        for (k, n) in m {
            let Some(n) = n.as_i64() else {
                return Err(Error::new(FALLBACK, "allowance count is not an integer"));
            };
            out.add(k, n);
        }
        Ok(out)
    }

    /// `self + other`: the sum of each key, positive counts only, `self`'s keys first.
    pub fn plus(&self, other: &Counter) -> Counter {
        let mut sum = self.clone();
        for (k, n) in &other.0 {
            sum.add(k, *n);
        }
        let mut out = Counter::default();
        for (k, n) in &sum.0 {
            if *n > 0 {
                out.add(k, *n);
            }
        }
        out
    }

    /// `self & other`: the smaller positive count of each key of `self`, in `self`'s order.
    pub fn and(&self, other: &Counter) -> Counter {
        let mut out = Counter::default();
        for (k, n) in &self.0 {
            let m = (*n).min(other.get(k));
            if m > 0 {
                out.add(k, m);
            }
        }
        out
    }

    pub fn to_value(&self) -> Value {
        Value::Object(self.0.iter().map(|(k, n)| (k.clone(), json!(n))).collect())
    }
}

/// `bytes.strip()`: ASCII whitespace at both ends.
fn strip_bytes(b: &[u8]) -> &[u8] {
    let ws = |c: &u8| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c);
    let start = b.iter().position(|c| !ws(c)).unwrap_or(b.len());
    let end = b.iter().rposition(|c| !ws(c)).map_or(start, |i| i + 1);
    &b[start..end.max(start)]
}

/// `bytes.splitlines()`: `\n`, `\r` and `\r\n` end lines.
fn splitlines_bytes(b: &[u8]) -> Vec<&[u8]> {
    let mut out = Vec::new();
    let (mut start, mut i) = (0, 0);
    while i < b.len() {
        match b[i] {
            b'\n' => {
                out.push(&b[start..i]);
                start = i + 1;
            }
            b'\r' => {
                out.push(&b[start..i]);
                if b.get(i + 1) == Some(&b'\n') {
                    i += 1;
                }
                start = i + 1;
            }
            _ => {}
        }
        i += 1;
    }
    if start < b.len() {
        out.push(&b[start..]);
    }
    out
}

/// `adjudicate(body, findings, controls, prior)`: match by multiset, so moving a line preserves
/// its debt and copying it does not. Updates each finding in place and returns the allowances.
pub fn adjudicate(
    body: &Body,
    findings: &mut [Value],
    controls: &Value,
    prior: &mut Counter,
) -> Result<Counter, Error> {
    let mut allowances = Counter::default();
    let mut lines_by_path: BTreeMap<String, Vec<Vec<u8>>> = BTreeMap::new();
    for f in findings.iter_mut() {
        let path = text(py::item(f, "path")?)?.to_string();
        if !lines_by_path.contains_key(&path) {
            let Some((_, content)) = body.iter().find(|(k, _)| *k == path) else {
                return Err(Error::raised("KeyError"));
            };
            let lines = splitlines_bytes(content)
                .into_iter()
                .map(<[u8]>::to_vec)
                .collect();
            lines_by_path.insert(path.clone(), lines);
        }
        let lines = &lines_by_path[&path];
        let line = py::item(f, "line")?
            .as_i64()
            .ok_or_else(|| Error::new(FALLBACK, "finding line is not a 64-bit integer"))?;
        let i = line - 1;
        let context: &[u8] = if i >= 0 && (i as usize) < lines.len() {
            strip_bytes(&lines[i as usize])
        } else {
            b""
        };
        let rule = py::item(f, "rule")?.clone();
        let key = hash(&json!([
            f["path"],
            rule,
            py::item(f, "message")?,
            mw_core::sha256_hex(context)
        ]))?;
        let mut inherited =
            prior.get(&key) > 0 && !py::within(py::item(controls, "protected")?, &rule)?;
        if text(&rule)?.ends_with(".syntax") {
            inherited = false;
        }
        if inherited {
            prior.add(&key, -1);
        }
        allowances.add(&key, 1);
        let state = if protected(&rule, controls)? {
            "blocking"
        } else if py::within(py::item(controls, "shadow")?, &rule)? {
            "shadow"
        } else if inherited {
            "debt"
        } else if py::within(py::item(controls, "advisory")?, &rule)?
            || py::item(f, "severity")? == &json!("warning")
        {
            "advisory"
        } else {
            "blocking"
        };
        let m = f.as_object_mut().expect("finding is a dict");
        m.insert("fingerprint".into(), json!(key));
        m.insert("inherited".into(), json!(inherited));
        m.insert("rerun".into(), json!("quality.scan"));
        m.insert("state".into(), json!(state));
    }
    Ok(allowances)
}

/// `time.perf_counter()`.
pub fn perf_counter() -> f64 {
    static START: OnceLock<Instant> = OnceLock::new();
    START.get_or_init(Instant::now).elapsed().as_secs_f64()
}

/// `execute(body, controls, adapters)`: every active pack's findings and its seconds.
pub fn execute(
    root: &Path,
    body: &Body,
    controls: &Value,
    adapters: &Map<String, Value>,
    clock: &dyn Fn() -> f64,
) -> Result<(Vec<Value>, Map<String, Value>), Error> {
    let (mut findings, mut times) = (Vec::new(), Map::new());
    let files: BTreeMap<String, Vec<u8>> = body.iter().cloned().collect();
    for pack in py::iterate(py::item(controls, "packs")?)? {
        let start = clock();
        let adapter = pack.as_str().and_then(|p| adapters.get(p));
        let batch = match adapter {
            Some(spec) => native::analyze(spec, body)?,
            None => packs::run(root, &pack, &files)?,
        };
        let name = text(&pack)?.to_string();
        times.insert(name, json!(clock() - start));
        for f in batch {
            findings.push(py::merge(&f, json!({ "pack": pack })));
        }
    }
    Ok((findings, times))
}

/// Python's `files` argument reduced to `{path: bytes}`, as `scan` reads it.
pub type Files = Body;

#[allow(clippy::too_many_arguments)]
pub fn scan(
    c: &mut Store,
    p: &Value,
    files: &Files,
    pins: &Value,
    bases: &Value,
    phase: &Value,
    candidate: &Value,
    edit: bool,
    intake: bool,
) -> Result<Value, Error> {
    scan_timed(
        c,
        p,
        files,
        pins,
        bases,
        phase,
        candidate,
        edit,
        intake,
        &perf_counter,
    )
}

/// `scan` with the clock `execute` reads.
#[allow(clippy::too_many_arguments)]
pub fn scan_timed(
    c: &mut Store,
    p: &Value,
    files: &Files,
    pins: &Value,
    bases: &Value,
    phase: &Value,
    candidate: &Value,
    edit: bool,
    intake: bool,
    clock: &dyn Fn() -> f64,
) -> Result<Value, Error> {
    let root = c.root.clone();
    let mut controls = plan(&root, p, false)?;
    require(py::truthy(py::item(&controls, "packs")?), "no_packs", "")?;
    require(
        py::eq(phase, &json!("history")) || py::eq(phase, &json!("holdout")),
        "invalid_phase",
        "",
    )?;
    let none = json!({});
    let quality = py::item(py::item(p, "policy")?, "quality")?;
    let Value::Object(native_specs) = py::get_default(quality, "native", &none)? else {
        return Err(Error::raised("AttributeError"));
    };
    let adapters: Map<String, Value> = native_specs
        .iter()
        .map(|(name, spec)| (format!("native:{name}"), spec.clone()))
        .collect();
    if edit {
        let kept: Vec<Value> = py::iterate(&controls["packs"])?
            .into_iter()
            .filter(|x| !x.as_str().is_some_and(|s| adapters.contains_key(s)))
            .collect();
        controls["packs"] = Value::Array(kept);
    }
    let body: Body = files.clone();
    // `prior` is None while an intake scan has not adjudicated its own findings yet.
    let mut prior: Option<Counter> = Some(Counter::default());
    let pid = py::item(p, "id")?;
    if !py::truthy(py::item(p, "managed")?) {
        if intake {
            prior = None;
        } else {
            let baseline = c.need_value("quality_baseline", pid)?;
            let mut same = true;
            for k in ["policy", "evaluator"] {
                same = same && py::eq(py::item(&baseline, k)?, py::item(&controls, k)?);
                if !same {
                    break;
                }
            }
            require(same, "refresh_baseline", "")?;
            let mut counted = Counter::from_value(py::item(&baseline, "allowances")?)?;
            if !py::eq(pins, bases) {
                let base = delivery_source(p, bases)?;
                let (mut old, _) = execute(&root, &base, &controls, &adapters, clock)?;
                let previous = adjudicate(&base, &mut old, &controls, &mut Counter::default())?;
                counted = counted.and(&previous);
            }
            prior = Some(counted);
        }
    }
    let (mut findings, times) = execute(&root, &body, &controls, &adapters, clock)?;
    let mut prior = match prior {
        Some(p) => p,
        None => adjudicate(&body, &mut findings, &controls, &mut Counter::default())?,
    };
    let counts = adjudicate(&body, &mut findings, &controls, &mut prior)?;
    let blocking: Vec<Value> = findings
        .iter()
        .filter(|f| f["state"] == json!("blocking"))
        .cloned()
        .collect();
    if edit {
        return Ok(json!({
            "findings": findings, "blocking": blocking, "seconds": times,
            "pending": adapters.keys().collect::<Vec<_>>(),
        }));
    }
    let mut proofs = Map::new();
    for name in py::iterate(&controls["packs"])? {
        let key = text(&name)?.to_string();
        let proof = match adapters.get(&key) {
            Some(spec) => native::prove(spec)?,
            None => packs::prove(&root, &name)?,
        };
        proofs.insert(key, proof);
    }
    let mut proven = true;
    for r in proofs.values() {
        let passed = py::truthy(py::get_default(r, "passed", &Value::Null)?)
            && py::truthy(py::item(r, "cases")?);
        if !passed {
            proven = false;
            break;
        }
    }
    require(proven, "pack_unavailable", "")?;
    let mut owners = Map::new();
    for (name, test) in &proofs {
        for ex in py::iterate(py::item(test, "cases")?)? {
            let rule = text(py::item(&ex, "rule")?)?.to_string();
            owners.insert(rule, json!(name));
        }
    }
    let mut listed = py::iterate(py::item(&controls, "protected")?)?;
    listed.extend(py::iterate(py::item(&controls, "advisory")?)?);
    for rule in &listed {
        py::value::hashable(rule)?;
    }
    require(
        listed
            .iter()
            .all(|r| r.as_str().is_some_and(|s| owners.contains_key(s))),
        "unknown_rule",
        "",
    )?;
    require(
        findings.iter().all(|f| {
            let owner = f["rule"]
                .as_str()
                .and_then(|r| owners.get(r))
                .unwrap_or(&Value::Null);
            py::eq(owner, &f["pack"])
        }),
        "unproved_rule",
        "",
    )?;
    let digests: Map<String, Value> = body
        .iter()
        .map(|(path, b)| (path.clone(), json!(mw_core::sha256_hex(b))))
        .collect();
    let revision = hash(&Value::Object(digests))?;
    let case = hash(&json!([
        pid,
        controls["policy"],
        controls["evaluator"],
        revision
    ]))?;
    let report_text =
        canonical(&json!({"findings": findings, "proofs": proofs, "controls": controls}))
            .map_err(|_| Error::raised("ValueError"))?;
    let report = c.blob(report_text.as_bytes())?;
    let mut states = Counter::default();
    for f in &findings {
        states.add(text(&f["state"])?, 1);
    }
    let item = json!({
        "project": pid, "revision": revision, "policy": controls["policy"],
        "evaluator": controls["evaluator"], "candidate": candidate, "case": case, "phase": phase,
        "seconds": times, "owners": owners, "report": report, "pins": pins,
        "blocking": blocking.iter().take(40).cloned().collect::<Vec<_>>(),
        "counts": states.to_value(),
    });
    let scan_id = hash(&json!([case, c.request, pid, candidate, pins]))?;
    let mut result = c.put("quality_scan", &scan_id, &obj(item), Some(0))?;
    let mut seen = Map::new();
    let full_seconds = py::sum(times.values())?;
    for (rule, name) in &owners {
        let key = hash(&json!([case, rule]))?;
        // Rechecking identical input cannot add samples, move phases or erase labels.
        if let Some(existing) = c.get("quality_case", &key)? {
            seen.insert(
                rule.clone(),
                json!({
                    "id": key, "phase": py::item(py::item(&existing, "row")?, "phase")?,
                    "rev": py::item(&existing, "rev")?,
                }),
            );
            continue;
        }
        let phase_for_rule = if py::within(&controls["shadow"], &json!(rule))? {
            json!("live")
        } else {
            phase.clone()
        };
        let rule_findings: Vec<Value> = findings
            .iter()
            .filter(|f| f["rule"] == json!(rule))
            .cloned()
            .collect();
        let row = json!({
            "case": case, "revision": revision, "policy": controls["policy"],
            "evaluator": controls["evaluator"], "phase": phase_for_rule,
            "findings": rule_findings, "seconds": times[text(name)?],
            "full_seconds": full_seconds, "defects": null,
        });
        c.put(
            "quality_case",
            &key,
            &obj(json!({"project": pid, "rule": rule, "scan": result["id"], "row": row})),
            Some(0),
        )?;
        seen.insert(
            rule.clone(),
            json!({"id": key, "phase": phase_for_rule, "rev": 1}),
        );
    }
    result["cases"] = Value::Object(seen);
    result["allowances"] = counts.to_value();
    Ok(result)
}

/// `ingest(c, p, pins=None, reports=None)`: record declarations and design evidence separately
/// from execution authority.
pub fn ingest(
    c: &mut Store,
    p: &Value,
    pins: Option<&Value>,
    reports: Option<Value>,
) -> Result<(), Error> {
    let pins = match pins {
        Some(v) if py::truthy(v) => v.clone(),
        _ => delivery_heads(p)?,
    };
    let reports = match reports {
        Some(r) => r,
        None => {
            let none = json!({});
            let mut out = Map::new();
            let Value::Object(mirrors) = py::item(p, "mirrors")? else {
                return Err(Error::raised("AttributeError"));
            };
            for (k, root) in mirrors {
                let reference = text(py::item(&pins, k)?)?;
                let preserved = py::get_default(p, "preserved_assets", &none)?;
                let preserved = py::get_opt(preserved, k)?;
                let preserved = match preserved {
                    None | Some(Value::Null) => None,
                    Some(Value::Object(m)) => Some(m),
                    Some(_) => return Err(Error::new(FALLBACK, "preserved assets are not a dict")),
                };
                out.insert(
                    k.clone(),
                    quality_git::inspect(text(root)?, reference, preserved)?,
                );
            }
            Value::Object(out)
        }
    };
    let Value::Object(report_map) = &reports else {
        return Err(Error::raised("AttributeError"));
    };
    let mut revisions = Map::new();
    for (name, item) in report_map {
        revisions.insert(name.clone(), py::item(item, "revision")?.clone());
    }
    require(
        py::eq(&Value::Object(revisions), &pins),
        "inventory_changed",
        "",
    )?;
    let blob = c.blob(
        canonical(&reports)
            .map_err(|_| Error::raised("ValueError"))?
            .as_bytes(),
    )?;
    let mut summary = Map::new();
    for (k, v) in report_map {
        let design: Vec<Value> = py::iterate(py::item(v, "design_sources")?)?
            .into_iter()
            .take(10)
            .collect();
        let Value::Object(agent) = py::item(v, "agent_sources")? else {
            return Err(Error::raised("AttributeError"));
        };
        let agent: Map<String, Value> = agent
            .iter()
            .take(12)
            .map(|(a, b)| (a.clone(), b.clone()))
            .collect();
        let skipped = match py::item(v, "skipped")? {
            Value::Array(a) => a.len(),
            Value::Object(m) => m.len(),
            Value::String(s) => py::len(s),
            _ => return Err(Error::raised("TypeError")),
        };
        let guidance = py::item(py::item(v, "guidance")?, "summary")?.clone();
        let base = py::item(v, "summary")?;
        let Value::Object(_) = base else {
            return Err(Error::new(FALLBACK, "inventory summary is not a dict"));
        };
        summary.insert(
            k.clone(),
            py::merge(
                base,
                json!({"design_sources": design, "agent_sources": agent, "skipped": skipped, "guidance": guidance}),
            ),
        );
    }
    let root = c.root.clone();
    let controls = plan(&root, p, false)?;
    let pid = py::item(p, "id")?;
    let id = text(pid)?.to_string();
    c.put(
        "quality_intake",
        &id,
        &obj(json!({
            "project": pid, "pins": pins, "report": blob, "summary": summary,
            "controls": controls, "gaps": super::project_extend::unread(p)?,
        })),
        None,
    )?;
    if py::truthy(&controls["packs"]) {
        // Inventory can describe opaque Git names, but a partial sample
        // cannot establish allowances, scan coverage or learning evidence.
        // Preserve any previous baseline until refresh has a complete tree.
        for v in report_map.values() {
            for row in py::iterate(py::item(v, "skipped")?)? {
                if py::item(&row, "path")?.is_null() {
                    return Ok(());
                }
            }
        }
        let prior = c.get("quality_baseline", &id)?;
        let same = match &prior {
            Some(prior) if py::truthy(prior) => {
                py::eq(py::item(prior, "policy")?, py::item(&controls, "policy")?)
                    && py::eq(
                        py::item(prior, "evaluator")?,
                        py::item(&controls, "evaluator")?,
                    )
            }
            _ => false,
        };
        let files = delivery_source(p, &pins)?;
        let result = scan(
            c,
            p,
            &files,
            &pins,
            &pins,
            &json!("history"),
            &Value::Null,
            false,
            !same,
        )?;
        let mut allowances = if py::truthy(py::item(p, "managed")?) {
            json!({})
        } else {
            result["allowances"].clone()
        };
        if same {
            let prior = prior.unwrap_or_default();
            // A repository that came later brings its own debt, as it would have at the first
            // look: what it had when it joined, or what is there now if it was part of the
            // project all along and could not be read before.
            let before = c.need_value("quality_scan", py::item(&prior, "scan")?)?;
            let known = py::item(&before, "pins")?;
            let Value::Object(now) = &pins else {
                return Err(Error::raised("AttributeError"));
            };
            let new: Vec<String> = now
                .keys()
                .filter(|k| !py::contains(known, &json!(k)))
                .cloned()
                .collect();
            let mut then = now.clone();
            if let Some(joined) = py::get_opt(p, "joined")? {
                let Value::Object(joined) = joined else {
                    return Err(Error::raised("AttributeError"));
                };
                for (name, row) in joined {
                    if new.contains(name) {
                        then.insert(name.clone(), py::item(row, "head")?.clone());
                    }
                }
            }
            let then = Value::Object(then);
            let mut brought = Counter::default();
            if !new.is_empty() {
                let first = if py::eq(&then, &pins) {
                    result.clone()
                } else {
                    let files = delivery_source(p, &then)?;
                    scan(
                        c,
                        p,
                        &files,
                        &then,
                        &then,
                        &json!("history"),
                        &Value::Null,
                        false,
                        true,
                    )?
                };
                let report = c.read_artifact(text(py::item(&first, "report")?)?)?;
                let report: Value = serde_json::from_slice(&report)
                    .map_err(|_| Error::raised("JSONDecodeError"))?;
                for f in py::iterate(py::item(&report, "findings")?)? {
                    let path = py::str(py::item(&f, "path")?);
                    let top = path.split('/').next().unwrap_or_default();
                    if new.iter().any(|n| n == top) {
                        brought.add(text(py::item(&f, "fingerprint")?)?, 1);
                    }
                }
            }
            let kept = Counter::from_value(py::item(&prior, "allowances")?)?
                .plus(&brought)
                .and(&Counter::from_value(&allowances)?);
            allowances = kept.to_value();
        }
        c.put(
            "quality_baseline",
            &id,
            &obj(json!({
                "project": pid, "scan": result["id"], "policy": controls["policy"],
                "evaluator": controls["evaluator"], "allowances": allowances,
            })),
            None,
        )?;
    }
    Ok(())
}

/// `trial(p, rule, controls=None)`: the binding a rule's evidence must match.
pub fn trial(
    root: &Path,
    p: &Value,
    rule: &Value,
    controls: Option<&Value>,
) -> Result<Value, Error> {
    let none = json!({});
    let planned;
    let controls = match controls {
        Some(c) => c,
        None => {
            planned = plan(root, p, false)?;
            let q = py::get_default(py::item(p, "policy")?, "quality", &none)?;
            let owned = owners(q)?;
            py::value::hashable(rule)?;
            require(
                rule.as_str().is_some_and(|r| owned.contains_key(r)),
                "unknown_rule",
                "",
            )?;
            &planned
        }
    };
    let trials = py::get_default(
        py::item(py::item(p, "policy")?, "quality")?,
        "trials",
        &none,
    )?;
    let Value::Object(_) = trials else {
        return Err(Error::new(FALLBACK, "trial settings are not a dict"));
    };
    let one = json!(1);
    Ok(py::merge(
        trials,
        json!({
            "rule": rule,
            "policy": py::item(controls, "policy")?,
            "evaluator": py::item(controls, "evaluator")?,
            "revision": py::get_default(p, "quality_revision", &one)?,
            "protected": protected(rule, controls)?,
        }),
    ))
}

/// Sorted strings common to both lists, as `sorted(set(a) & set(b))`.
fn common(a: &Value, b: &Value) -> Result<Vec<String>, Error> {
    let strings = |v: &Value| -> Result<Vec<String>, Error> {
        py::iterate(v)?
            .iter()
            .map(|x| {
                x.as_str()
                    .map(str::to_string)
                    .ok_or_else(|| Error::new(FALLBACK, "non-text label"))
            })
            .collect()
    };
    let right = strings(b)?;
    let mut out: Vec<String> = strings(a)?
        .into_iter()
        .filter(|x| right.contains(x))
        .collect();
    out.sort();
    out.dedup();
    Ok(out)
}

/// `_groups(c, p, binding, rule=None)`: graded rows per rule under one binding.
fn groups(
    c: &Store,
    p: &Value,
    binding: &Value,
    rule: Option<&Value>,
) -> Result<Map<String, Value>, Error> {
    let mut out: Map<String, Value> = Map::new();
    let pid = py::item(p, "id")?;
    for case in c.all("quality_case")? {
        if !py::eq(py::item(&case, "project")?, pid) {
            continue;
        }
        if let Some(rule) = rule
            && !py::eq(py::item(&case, "rule")?, rule)
        {
            continue;
        }
        let mut row = py::item(&case, "row")?.clone();
        let mut drift = false;
        for k in ["policy", "evaluator"] {
            if !py::eq(py::item(&row, k)?, py::item(binding, k)?) {
                drift = true;
                break;
            }
        }
        if drift {
            continue;
        }
        if py::truthy(py::get_default(&row, "covered", &Value::Null)?) {
            let key = hash(&json!([
                py::item(&row, "case")?,
                py::item(&case, "covered_by")?
            ]))?;
            let other = c.get("quality_case", &key)?;
            let verified = match &other {
                Some(o) if py::truthy(o) => py::item(py::item(o, "row")?, "defects")?.clone(),
                _ => Value::Null,
            };
            let verified = if py::truthy(&verified) {
                verified
            } else {
                json!([])
            };
            let covered = common(&row["covered"], &verified)?;
            row = py::merge(&row, json!({ "covered": covered }));
        }
        let name = text(&case["rule"])?.to_string();
        match out.get_mut(&name) {
            Some(Value::Array(rows)) => rows.push(row),
            _ => {
                out.insert(name, json!([row]));
            }
        }
    }
    Ok(out)
}

/// `samples(c, p, spec)`.
pub fn samples(c: &Store, p: &Value, spec: &Value) -> Result<Vec<Value>, Error> {
    let rule = py::item(spec, "rule")?;
    let mut found = groups(c, p, spec, Some(rule))?;
    Ok(match rule.as_str().and_then(|r| found.shift_remove(r)) {
        Some(Value::Array(rows)) => rows,
        _ => Vec::new(),
    })
}

/// `_paused(c, p, policy)`: a restore cancels standing permission for that rule in this policy
/// revision.
fn paused(c: &Store, p: &Value, policy: &Value) -> Result<Vec<Value>, Error> {
    let mut out = Vec::new();
    let pid = py::item(p, "id")?;
    for x in c.all("quality_change")? {
        if py::eq(py::item(&x, "project")?, pid)
            && py::eq(py::item(&x, "state")?, &json!("active"))
            && py::eq(py::get_default(&x, "policy", &Value::Null)?, policy)
        {
            let rule = py::item(&x, "rule")?.clone();
            py::value::hashable(&rule)?;
            out.push(rule);
        }
    }
    Ok(out)
}

/// `portfolio(c, p)`: project-level read model. Never scan, grade, or activate rules here.
pub fn portfolio(c: &Store, p: &Value) -> Result<Value, Error> {
    let none = json!({});
    let empty = json!([]);
    let q = py::get_default(py::item(p, "policy")?, "quality", &none)?;
    let controls = plan(&c.root, p, true)?;
    let policy = py::get_default(&controls, "policy", &Value::Null)?.clone();
    let evaluator = py::get_default(&controls, "evaluator", &Value::Null)?.clone();
    let grouped = if py::truthy(&evaluator) {
        groups(c, p, &controls, None)?
    } else {
        Map::new()
    };
    let stopped = if py::truthy(py::get_default(q, "auto_retire", &Value::Null)?) {
        paused(c, p, &policy)?
    } else {
        Vec::new()
    };
    let mut owned: Vec<(String, Value)> = owners(q)?.into_iter().collect();
    owned.sort_by(|a, b| a.0.cmp(&b.0));
    let mut rules: Vec<Value> = Vec::new();
    for (rule, pack) in owned {
        let rule_v = json!(rule);
        let spec = trial(&c.root, p, &rule_v, Some(&controls))?;
        let rows: Vec<Value> = match grouped.get(&rule) {
            Some(Value::Array(r)) => r.clone(),
            _ => Vec::new(),
        };
        let mut result = learning::evaluate(&spec, &rows);
        if !py::truthy(py::item(&controls, "evaluator")?) {
            result = json!({"verdict": "inconclusive", "reason": "evaluator_unavailable", "metrics": {}});
        }
        let metrics = py::item(&result, "metrics")?.clone();
        let shadow = py::within(py::item(&controls, "shadow")?, &rule_v)?;
        let observation = if rows.is_empty() || !py::truthy(&metrics) {
            "unobserved"
        } else if !py::truthy(py::item(&metrics, "findings")?) {
            "never_fired"
        } else if py::truthy(py::item(&metrics, "ungraded")?) {
            "ungraded"
        } else {
            "graded"
        };
        let holdout = py::get_default(&metrics, "holdout", &none)?;
        let mut item = json!({
            "rule": rule, "pack": pack, "protected": py::item(&spec, "protected")?,
            "auto_retire": py::within(py::get_default(q, "auto_retire", &empty)?, &rule_v)?,
            "paused": stopped.iter().any(|x| py::eq(x, &rule_v)),
            "state": if shadow { "shadow" } else { "active" },
            "observation": observation,
            "verdict": py::item(&result, "verdict")?, "reason": py::item(&result, "reason")?,
            "proof": py::get_default(&result, "proof", &Value::Null)?,
            "holdout_firings": py::get_default(holdout, "firing_cases", &Value::Null)?,
            "holdout_loss_upper": py::get_default(holdout, "loss_upper_95", &Value::Null)?,
        });
        for key in [
            "cases",
            "findings",
            "firing_cases",
            "ungraded",
            "defects",
            "false_positives",
            "unique_defects",
            "review_seconds",
            "saved_seconds",
        ] {
            item[key] = py::get_default(&metrics, key, &Value::Null)?.clone();
        }
        if shadow {
            let retired = py::item(py::item(p, "policy")?, "quality_retired")?;
            let decision = py::item(py::item(retired, &rule)?, "decision")?;
            let status = learning::monitor(&spec, decision, &rows, false, true)?;
            item["decision_proof"] = py::item(decision, "proof")?.clone();
            item["monitor"] = py::item(&status, "verdict")?.clone();
            item["monitor_reason"] = py::item(&status, "reason")?.clone();
        }
        rules.push(item);
    }
    let count = |f: &dyn Fn(&Value) -> bool| rules.iter().filter(|x| f(x)).count();
    let protected_n = py::sum(rules.iter().map(|x| &x["protected"]))?;
    let mut observations = Counter::default();
    for x in &rules {
        observations.add(text(&x["observation"])?, 1);
    }
    let summary = json!({
        "rules": rules.len(),
        "protected": protected_n,
        "shadow": count(&|x| x["state"] == json!("shadow")),
        "eligible": count(&|x| x["verdict"] == json!("retire") && x["state"] == json!("active")),
        "observations": observations.to_value(),
    });
    Ok(json!({
        "project": py::item(p, "id")?, "packs": py::item(&controls, "packs")?, "policy": policy,
        "evaluator": evaluator, "rules": rules, "summary": summary,
    }))
}

/// `c.put(kind, id, data, expected)` where `expected` came from a request: `None` skips the check;
/// any value that cannot equal an integer revision makes it stale, as Python's `rev == expected`.
fn expected(v: &Value) -> Option<i64> {
    match v {
        Value::Null => None,
        Value::Bool(b) => Some(i64::from(*b)),
        Value::Number(n) => match n.as_i64() {
            Some(i) => Some(i),
            None => {
                let f = n.as_f64().unwrap_or(f64::NAN);
                if f.fract() == 0.0 && f.abs() < 9.0e18 {
                    Some(f as i64)
                } else {
                    Some(i64::MIN)
                }
            }
        },
        _ => Some(i64::MIN),
    }
}

/// `change(c, p, rule, expected, reason, decision=None, automatic=False)`.
#[allow(clippy::too_many_arguments)]
pub fn change(
    c: &mut Store,
    p: &Value,
    rule: &Value,
    expected_rev: &Value,
    reason: &Value,
    decision: Option<&Value>,
    automatic: bool,
) -> Result<Value, Error> {
    let mut policy = py::item(p, "policy")?.clone();
    let none = json!({});
    let Value::Object(mut retired) = py::get_default(&policy, "quality_retired", &none)?.clone()
    else {
        return Err(Error::new(FALLBACK, "retired rules are not a dict"));
    };
    let decided = decision.is_some_and(py::truthy);
    if decided {
        py::value::hashable(rule)?;
        require(
            !rule.as_str().is_some_and(|r| retired.contains_key(r)),
            "already_retired",
            "",
        )?;
        require(
            !protected(rule, py::item(&policy, "quality")?)?,
            "protected_rule",
            "",
        )?;
        retired.insert(
            text(rule)?.to_string(),
            decision.cloned().unwrap_or_default(),
        );
    } else {
        py::value::hashable(rule)?;
        let key = rule.as_str().filter(|r| retired.contains_key(*r));
        require(key.is_some(), "not_retired", "")?;
        retired.shift_remove(key.unwrap_or_default());
    }
    let pm = policy.as_object_mut().expect("policy is a dict");
    if !retired.is_empty() {
        pm.insert("quality_retired".into(), Value::Object(retired));
    } else {
        pm.shift_remove("quality_retired");
    }
    let pid = text(py::item(p, "id")?)?.to_string();
    let updated = c.put(
        "project",
        &pid,
        &obj(py::merge(p, json!({ "policy": policy }))),
        expected(expected_rev),
    )?;
    let intake = c.need("quality_intake", &pid)?;
    let root = c.root.clone();
    let controls = plan(&root, &updated, false)?;
    if decided {
        require(
            py::within(py::item(&controls, "shadow")?, rule)?,
            "stale_scan",
            "",
        )?;
    }
    c.put(
        "quality_intake",
        &pid,
        &obj(py::merge(&intake, json!({ "controls": controls }))),
        None,
    )?;
    let key = hash(&json!([pid, rule, c.request]))?;
    let decision_value = match decision {
        Some(d) if decided => py::item(d, "decision")?.clone(),
        _ => Value::Null,
    };
    c.put(
        "quality_change",
        &key,
        &obj(json!({
            "project": pid, "rule": rule, "reason": reason, "project_revision": updated["rev"],
            "policy": py::item(&controls, "policy")?, "automatic": automatic,
            "state": if decided { "shadow" } else { "active" }, "decision": decision_value,
        })),
        Some(0),
    )
}

/// `_retire`: check the current binding and complete evidence inside the grading transaction.
fn retire(
    c: &mut Store,
    p: &Value,
    rule: &Value,
    proof: &Value,
    expected_rev: &Value,
    automatic: bool,
) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    let root = c.root.clone();
    let spec = trial(&root, p, rule, None)?;
    let result = learning::evaluate(&spec, &samples(c, p, &spec)?);
    let ok = py::item(&result, "verdict")? == &json!("retire")
        && py::eq(py::item(&result, "proof")?, proof);
    require(ok, "insufficient_evidence", "")?;
    for key in py::iterate(py::item(&result, "evidence")?)? {
        let case = c.need("quality_case", &hash(&json!([key, rule]))?)?;
        let scan = c.need_value("quality_scan", py::item(&case, "scan")?)?;
        require(
            py::eq(py::item(&scan, "case")?, &key)
                && py::eq(py::item(&scan, "project")?, py::item(p, "id")?),
            "wrong_scan",
            "",
        )?;
        let Value::String(report) = py::item(&scan, "report")? else {
            return Err(Error::raised("TypeError"));
        };
        c.read_artifact(report)?;
    }
    let bound = json!({
        "policy": py::item(&spec, "policy")?, "evaluator": py::item(&spec, "evaluator")?,
        "decision": result,
    });
    let reason = py::item(&result, "reason")?.clone();
    change(c, p, rule, expected_rev, &reason, Some(&bound), automatic)
}

/// `set(a) <= set(b)` for request labels and stored defects.
fn subset(a: &Value, b: &Value) -> Result<bool, Error> {
    let left = py::iterate(a)?;
    let right = py::iterate(b)?;
    for x in left.iter().chain(right.iter()) {
        py::value::hashable(x)?;
    }
    Ok(left.iter().all(|x| right.iter().any(|y| py::eq(x, y))))
}

/// `review(c, p, spec, a)`: label one scan for one rule, then check every active retirement.
pub fn review(c: &mut Store, p: &Value, spec: &Value, a: &Value) -> Result<Value, Error> {
    let root = c.root.clone();
    let report = c.need_value("quality_scan", py::item(a, "scan")?)?;
    let rule = py::item(spec, "rule")?.clone();
    require(
        py::eq(py::item(&report, "project")?, py::item(p, "id")?)
            && py::within(py::item(&report, "owners")?, &rule)?,
        "wrong_scan",
        "",
    )?;
    let mut current = true;
    for k in ["policy", "evaluator"] {
        if !py::eq(py::item(&report, k)?, py::item(spec, k)?) {
            current = false;
            break;
        }
    }
    require(current, "stale_scan", "")?;
    let case = c.need("quality_case", &hash(&json!([report["case"], rule]))?)?;
    let reference = py::get_default(a, "reference", &Value::Null)?;
    require(
        reference.as_str().is_some_and(|s| !py::strip(s).is_empty()),
        "missing_reference",
        "",
    )?;
    let mut labels = Map::new();
    for k in ["covered", "escapes", "review_seconds", "without_seconds"] {
        if let Some(v) = a.get(k) {
            labels.insert(k.into(), v.clone());
        }
    }
    for (k, v) in [
        ("covered", json!([])),
        ("escapes", json!([])),
        ("review_seconds", Value::Null),
        ("without_seconds", Value::Null),
    ] {
        if !labels.contains_key(k) {
            labels.insert(k.into(), v);
        }
    }
    if py::truthy(&labels["covered"]) {
        let other = c.need(
            "quality_case",
            &hash(&json!([report["case"], py::item(a, "covered_by")?]))?,
        )?;
        let other_rule = py::item(&other, "rule")?;
        let planned = plan(&root, p, false)?;
        let defects = |other: &Value| -> Result<Value, Error> {
            let d = py::item(py::item(other, "row")?, "defects")?;
            Ok(if py::truthy(d) { d.clone() } else { json!([]) })
        };
        let verified = py::within(py::item(&planned, "protected")?, other_rule)?
            && !py::eq(other_rule, &rule)
            && subset(&labels["covered"], &defects(&other)?)?;
        require(verified, "unverified_coverage", "")?;
    }
    let mut row = py::merge(
        py::item(&case, "row")?,
        json!({ "defects": py::item(a, "defects")? }),
    );
    for (k, v) in &labels {
        row[k.as_str()] = v.clone();
    }
    let mut observed = learning::observe(spec, &row)?;
    let covered_by = py::get_default(a, "covered_by", &Value::Null)?.clone();
    observed["reference"] = json!(hash(&json!([c.actor, a["reference"], covered_by]))?);
    let case_id = text(py::item(&case, "id")?)?.to_string();
    let data = py::merge(
        &case,
        json!({
            "row": observed, "reference": a["reference"], "covered_by": covered_by,
            "reviewer": c.actor,
        }),
    );
    let mut row = c.put(
        "quality_case",
        &case_id,
        &obj(data),
        expected(py::item(a, "expected")?),
    )?;
    let mut p = p.clone();
    let none = json!({});
    let active: Vec<(String, Value)> =
        match py::get_default(&p["policy"], "quality_retired", &none)? {
            Value::Object(m) => m.iter().map(|(k, v)| (k.clone(), v.clone())).collect(),
            _ => return Err(Error::raised("AttributeError")),
        };
    for (name, item) in active {
        let name_v = json!(name);
        let bound = trial(&root, &p, &name_v, None)?;
        let decision = py::item(&item, "decision")?;
        let rows = samples(c, &p, &bound)?;
        let check = learning::monitor(&bound, decision, &rows, false, true)?;
        if py::item(&check, "verdict")? == &json!("rollback") {
            let rev = py::item(&p, "rev")?.clone();
            let reason = py::item(&check, "reason")?.clone();
            row["restored"] = change(c, &p, &name_v, &rev, &reason, None, false)?;
            p = c.need_value("project", py::item(&p, "id")?)?;
        }
    }
    let empty = json!([]);
    let eligible = !observed["defects"].is_null()
        && !py::truthy(py::item(spec, "protected")?)
        && py::within(
            py::get_default(
                py::item(py::item(&p, "policy")?, "quality")?,
                "auto_retire",
                &empty,
            )?,
            &rule,
        )?
        && !py::within(
            py::get_default(py::item(&p, "policy")?, "quality_retired", &none)?,
            &rule,
        )?
        && !paused(c, &p, py::item(spec, "policy")?)?
            .iter()
            .any(|x| py::eq(x, &rule));
    if eligible {
        let decision = learning::evaluate(spec, &samples(c, &p, spec)?);
        if py::item(&decision, "verdict")? == &json!("retire") {
            let proof = py::item(&decision, "proof")?.clone();
            let rev = py::item(&p, "rev")?.clone();
            row["retired"] = retire(c, &p, &rule, &proof, &rev, true)?;
        }
    }
    Ok(row)
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    if op == "guidance.selection" {
        return super::guidance_delivery::inspect(c, a);
    }
    if op == "guidance.audit" {
        return super::guidance::audit(c, a);
    }
    if op == "quality.packs" {
        return Ok(json!({"packs": packs::packs(), "rules": packs::rules()}));
    }
    if op == "quality.prove" {
        let root = c.root.clone();
        return packs::prove(&root, py::item(a, "pack")?);
    }
    if op == "quality.inventory" {
        if py::within(a, &json!("path"))? {
            let path = text(&a["path"])?;
            let head = json!("HEAD");
            let reference = text(py::get_default(a, "ref", &head)?)?;
            return quality_git::inspect(path, reference, None);
        }
        let intake = c.need_value("quality_intake", py::item(a, "project")?)?;
        let Value::String(report) = py::item(&intake, "report")? else {
            return Err(Error::raised("TypeError"));
        };
        let bytes = c.read_artifact(report)?;
        return match crate::py::json::loads(&bytes) {
            Ok(v) => Ok(v),
            Err(crate::py::json::Loads::Invalid(name)) => Err(Error::raised(name)),
            Err(crate::py::json::Loads::Unrepresentable) => Err(Error::new(
                FALLBACK,
                "inventory report outside Rust's range",
            )),
        };
    }
    let p = c.need_value("project", py::item(a, "project")?)?;
    if op == "quality.scan" {
        let bases = delivery_heads(&p)?;
        let pins = py::get_default(a, "pins", &bases)?.clone();
        let mut valid = text_set(&pins)? == text_set(&bases)?;
        if valid {
            let Value::Object(values) = &pins else {
                return Err(Error::raised("AttributeError"));
            };
            for sha in values.values() {
                let Value::String(sha) = sha else {
                    return Err(Error::raised("TypeError"));
                };
                if PIN.fullmatch(sha).is_none() {
                    valid = false;
                    break;
                }
            }
        }
        require(valid, "invalid_pins", "")?;
        let files = delivery_source(&p, &pins)?;
        let phase = py::get_default(a, "phase", &json!("history"))?.clone();
        return scan(
            c,
            &p,
            &files,
            &pins,
            &bases,
            &phase,
            &Value::Null,
            false,
            false,
        );
    }
    let rule = py::item(a, "rule")?.clone();
    if op == "quality.restore" {
        let expected_rev = py::item(a, "expected")?.clone();
        return change(c, &p, &rule, &expected_rev, &json!("manual"), None, false);
    }
    let root = c.root.clone();
    let spec = trial(&root, &p, &rule, None)?;
    if op == "quality.review" {
        return review(c, &p, &spec, a);
    }
    if op == "quality.retire" {
        let proof = py::item(a, "proof")?.clone();
        let expected_rev = py::item(a, "expected")?.clone();
        return retire(c, &p, &rule, &proof, &expected_rev, false);
    }
    let rows = samples(c, &p, &spec)?;
    Ok(learning::evaluate(&spec, &rows))
}

/// `guidance_delivery.settings(policy)`.
fn guidance_delivery_settings(policy: &Value) -> Result<(), Error> {
    super::guidance_delivery::settings(policy).map(|_| ())
}

/// `delivery.heads(p)`.
fn delivery_heads(p: &Value) -> Result<Value, Error> {
    super::delivery::heads(p)
}

/// `delivery.source(p, pins)`, reduced to `{path: bytes}`.
fn delivery_source(p: &Value, pins: &Value) -> Result<Body, Error> {
    Ok(super::delivery::source(p, pins)?
        .into_iter()
        .map(|(name, _, data)| (name, data))
        .collect())
}

/// `set(x)` where only text members can equal a set of names: `None` when a member is not text.
fn text_set(v: &Value) -> Result<Option<std::collections::BTreeSet<String>>, Error> {
    let mut out = std::collections::BTreeSet::new();
    let mut text_only = true;
    for member in py::iterate(v)? {
        py::hashable(&member)?;
        match member {
            Value::String(s) => {
                out.insert(s);
            }
            _ => text_only = false,
        }
    }
    Ok(text_only.then_some(out))
}

/// `r"[a-f0-9]{40}(?:[a-f0-9]{24})?"`.
static PIN: std::sync::LazyLock<crate::pylib::re::Regex> =
    std::sync::LazyLock::new(|| crate::pylib::re::Regex::new(r"[a-f0-9]{40}(?:[a-f0-9]{24})?"));
