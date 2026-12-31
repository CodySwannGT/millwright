//! Port of `engine/delivery_readiness.py`: starting-state requirements for local verification.
//! Planning never starts a runtime. Helper-only: `delivery`, `delivery_checks`, `delivery_review`,
//! `delivery_environment`, `knowledge`, `readiness` and `readiness_operations` call it.
//!
//! `START` is a payload that runs inside the pinned image with the project's protected command;
//! it stays Python and is kept byte for byte (its digest is stored in every observation).
//! `assess` reaches `knowledge.pins` and `delivery.heads`, which are not in Rust yet (`pending`).

use super::delivery_checks as checks;
use super::delivery_environment as environments;
use super::delivery_rollout;
use super::execution;
use super::readiness_operations::result;
use crate::py;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, require, uid};
use serde_json::{Map, Value, json};
use std::path::Path;

pub const CONTROL: &str = "millwright.environment";
pub const FAILURE: &str = "environment_unavailable";

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn text(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

fn s(x: &str) -> Value {
    Value::String(x.into())
}

fn invalid() -> Error {
    Error::new("invalid_environment_policy", "")
}

/// `re.fullmatch("[a-z][a-z0-9_]{0,63}", name)`.
fn requirement_name(name: &str) -> bool {
    let mut chars = name.chars();
    chars.next().is_some_and(|c| c.is_ascii_lowercase())
        && name.chars().count() <= 64
        && chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_')
}

/// `re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", name)`.
fn table_name(name: &str) -> bool {
    let mut chars = name.chars();
    chars
        .next()
        .is_some_and(|c| c.is_ascii_alphabetic() || c == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

/// `re.fullmatch("[0-9a-f]{64}", name)`.
fn hex64(name: &str) -> bool {
    name.len() == 64 && name.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// `type(v) is int`.
fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

pub fn validate(cfg: &Value) -> Result<(), Error> {
    const KEYS: [&str; 6] = ["mode", "adapter", "schema", "seed", "counts", "requires"];
    let Value::Object(m) = cfg else {
        return Err(invalid());
    };
    require(
        m.keys().all(|k| KEYS.contains(&k.as_str())),
        "invalid_environment_policy",
        "",
    )?;
    let empty = json!([]);
    let needs = m.get("requires").unwrap_or(&empty);
    let automatic = s("automatic");
    let mode = m.get("mode").unwrap_or(&automatic);
    let archive = s("archive");
    let adapter = m.get("adapter").unwrap_or(&archive);
    let ok = ["automatic", "required", "disabled"]
        .iter()
        .any(|x| py::eq(mode, &s(x)))
        && match needs {
            Value::Array(items) => {
                items.len() <= 32
                    && items
                        .iter()
                        .all(|x| x.as_str().is_some_and(requirement_name))
                    && {
                        let mut seen: Vec<&str> = items.iter().filter_map(Value::as_str).collect();
                        seen.sort_unstable();
                        seen.dedup();
                        seen.len() == items.len()
                    }
                    && !(!items.is_empty()
                        && m.get("mode").is_some_and(|x| py::eq(x, &s("disabled"))))
            }
            _ => false,
        }
        && adapter.as_str().is_some_and(|a| !a.is_empty())
        && text(cfg)?.len() <= 65536;
    require(ok, "invalid_environment_policy", "")?;
    if m.get("adapter").is_some_and(|a| py::eq(a, &s("sqlite"))) {
        let tables = m.get("counts");
        let seed = m.get("seed").cloned().unwrap_or(s(""));
        let ok = m
            .get("schema")
            .and_then(Value::as_str)
            .is_some_and(|schema| !py::strip(schema).is_empty())
            && seed.is_string()
            && match tables {
                Some(Value::Object(t)) if !t.is_empty() => t
                    .iter()
                    .all(|(k, v)| table_name(k) && is_int(v) && v.as_i64().is_none_or(|n| n >= 0)),
                _ => false,
            };
        require(ok, "invalid_environment_policy", "")?;
    } else {
        require(
            !["schema", "seed", "counts"]
                .iter()
                .any(|k| m.contains_key(*k)),
            "invalid_environment_policy",
            "",
        )?;
    }
    Ok(())
}

/// `explicit(cfg)` for a validated `cfg`.
pub fn explicit(cfg: &Value) -> Result<bool, Error> {
    let mode = py::get(cfg, "mode", &Value::Null)?;
    Ok(!py::eq(mode, &s("disabled"))
        && (py::eq(mode, &s("required"))
            || py::truthy(py::get(cfg, "requires", &Value::Null)?)
            || cfg.get("adapter").is_some()))
}

/// Older controllers reject an unknown required executor. Keep that fence project-local.
pub fn enroll(policy: &Value, prior: Option<&Value>) -> Result<Value, Error> {
    require(policy.is_object(), "invalid_environment_policy", "")?;
    delivery_rollout::enabled(policy)?;
    let empty = json!({});
    let cfg = py::get(policy, "environment", &empty)?;
    validate(cfg)?;
    for key in ["checks", "remote_checks"] {
        if let Some(Value::Array(items)) = policy.get(key) {
            let reserved = items
                .iter()
                .any(|x| x.is_object() && py::eq(x.get("id").unwrap_or(&Value::Null), &s(CONTROL)));
            require(!reserved, "reserved_check", "")?;
        }
    }
    let none = json!([]);
    let rules = py::get(policy, "required", &none)?;
    let listed = |rules: &Value| match rules {
        Value::Array(items) => items.iter().any(|r| py::eq(r, &s(CONTROL))),
        _ => false,
    };
    if listed(rules) {
        let ok = match prior {
            Some(p) if py::truthy(p) => py::within(py::get(p, "required", &none)?, &s(CONTROL))?,
            _ => false,
        };
        require(ok, "reserved_check", "")?;
    }
    if explicit(cfg)? {
        let Value::Array(items) = rules else {
            return Err(invalid());
        };
        if !listed(rules) {
            let mut required = items.clone();
            required.push(s(CONTROL));
            return Ok(py::merge(policy, json!({"required": required})));
        }
    } else if listed(rules) {
        let kept: Vec<Value> = rules
            .as_array()
            .into_iter()
            .flatten()
            .filter(|r| !py::eq(r, &s(CONTROL)))
            .cloned()
            .collect();
        return Ok(py::merge(policy, json!({"required": kept})));
    }
    Ok(policy.clone())
}

pub fn contract(policy: &Value) -> Result<Value, Error> {
    let empty = json!({});
    let cfg = py::get(policy, "environment", &empty)?;
    match validate(cfg) {
        Ok(()) => {}
        Err(e) if py::is_error(&e) => {
            return Ok(
                json!({"mode": "invalid", "active": true, "missing": ["valid_policy"],
                             "adapter": "unknown"}),
            );
        }
        Err(e) => return Err(e),
    }
    let mode = py::get(cfg, "mode", &s("automatic"))?.clone();
    let product = py::truthy(py::get(policy, "product", &Value::Null)?);
    let active = !py::eq(&mode, &s("disabled"))
        && (product || py::truthy(py::get(policy, "prd_checks", &Value::Null)?) || explicit(cfg)?);
    let adapter = if product {
        s("orchard")
    } else {
        py::get(cfg, "adapter", &s("archive"))?.clone()
    };
    let mut needs: Vec<String> = py::iterate(py::get(cfg, "requires", &json!([]))?)?
        .iter()
        .map(|n| n.as_str().unwrap_or_default().to_string())
        .collect();
    needs.sort();
    let baseline = if needs.iter().any(|n| n == "empty") {
        "empty"
    } else {
        "ready"
    };
    let supplied = environments::capabilities(&adapter, cfg, &s(baseline))?;
    let mut missing: Vec<String> = Vec::new();
    for n in &needs {
        if !supplied.contains(n) && !missing.contains(n) {
            missing.push(n.clone());
        }
    }
    let mut add = |x: &str| {
        if !missing.iter().any(|m| m == x) {
            missing.push(x.into());
        }
    };
    let remote = py::truthy(py::get(policy, "remote_checks", &Value::Null)?);
    if active {
        if !py::eq(
            py::get(policy, "image", &s(checks::PYTHON))?,
            &s(checks::PYTHON),
        ) {
            add("qualified_image");
        }
        let unqualified = if product {
            !py::eq(py::get(cfg, "adapter", &s("orchard"))?, &s("orchard"))
        } else {
            !(py::eq(&adapter, &s("archive")) || py::eq(&adapter, &s("sqlite")))
        };
        if unqualified {
            add("qualified_adapter");
        }
        if remote
            && (py::eq(&mode, &s("required"))
                || !(product
                    || py::truthy(py::get(policy, "checks", &Value::Null)?)
                    || py::truthy(py::get(policy, "prd_checks", &Value::Null)?)))
        {
            add("remote_attestation");
        }
    }
    missing.sort();
    Ok(json!({
        "mode": mode, "active": active, "adapter": adapter, "requires": needs,
        "baseline": baseline, "missing": missing,
        "scope": if product { "browser" } else { "local" },
        "remote": if remote { s("unverified") } else { Value::Null },
    }))
}

/// `START`: runs in the same sandbox as the protected command. It uses isolated imports before
/// loading project code, leaves stdin for the journey and execs away the nonce.
pub fn start() -> String {
    format!("{}{}", environments::INSPECT, START_TAIL)
}

const START_TAIL: &str = r##"
def inspect(expected, artifact):
    actual=observe(expected, 0)
    if (actual['uid']!=65534 or actual['interfaces']!=['lo'] or actual['artifact']!=artifact
            or {k:v['counts'] for k,v in actual['databases'].items()}!=expected):
        raise RuntimeError('unexpected starting state')
    return actual

nonce, artifact, data=sys.argv[1:4]
cfg=json.loads(data)
phase='source'
try:
    actual=inspect({},artifact)
    if cfg.get('adapter')=='sqlite':
        path=Path('/tmp/fixture.sqlite')
        empty=dict.fromkeys(cfg['counts'],0)
        def create():
            db=sqlite3.connect(path)
            try:
                db.executescript(cfg['schema'])
                if any(db.execute('SELECT count(*) FROM "'+key+'"').fetchone()[0] for key in empty):
                    raise RuntimeError('schema was not empty')
                if not cfg['empty']:
                    db.executescript(cfg.get('seed',''))
            finally:
                db.close()
            return inspect({'fixture.sqlite':empty if cfg['empty'] else cfg['counts']},artifact)
        # Compare independent creations including contents, not just table counts.
        phase='fixture'
        reference=create()
        path.unlink()
        actual=create()
        phase='repeat'
        if reference!=actual:
            raise RuntimeError('fixture changed on repeat')
except (sqlite3.Error, RuntimeError, OSError, tarfile.TarError):
    print(nonce+json.dumps(dict(failed=phase)),flush=True)
    sys.exit(1)
print(nonce+json.dumps(actual,sort_keys=True),flush=True)
os.execvp(sys.argv[4],sys.argv[4:])
"##;

/// `Path(p).name`.
fn path_name(p: &Path) -> String {
    let full = super::ops_writer::pathlib_str(&p.to_string_lossy());
    match full.rsplit_once('/') {
        Some((_, name)) => name.to_string(),
        None if full == "." => String::new(),
        None => full,
    }
}

/// `command[:n]` and `command[n:]` of a list or string. A dict has no such key (slices are
/// hashable since Python 3.12); other values are not subscriptable.
fn split_items(command: &Value, n: usize) -> Result<(Vec<Value>, Vec<Value>), Error> {
    let items = match command {
        Value::Array(_) | Value::String(_) => py::iterate(command)?,
        Value::Object(_) => return Err(Error::raised("KeyError")),
        _ => return Err(Error::raised("TypeError")),
    };
    let n = n.min(items.len());
    Ok((items[..n].to_vec(), items[n..].to_vec()))
}

/// `wrap(artifact, policy, command, driver=driver)`: the command to run and the token `unwrap`
/// needs (`None` when the starting state is not protected).
pub fn wrap(
    artifact: &Path,
    policy: &Value,
    command: &Value,
    driver: bool,
) -> Result<(Value, Value), Error> {
    let spec = contract(policy)?;
    require(!py::truthy(&spec["missing"]), FAILURE, "")?;
    let protect = py::truthy(&spec["active"]) && !py::eq(&spec["adapter"], &s("orchard"));
    let mut command = command.clone();
    if driver {
        // The controller driver consumes this before forking or importing user code.
        let (head, tail) = split_items(&command, 4)?;
        let mut words = head;
        words.push(json!(i64::from(protect).to_string()));
        words.extend(tail);
        command = Value::Array(words);
    }
    if !protect {
        return Ok((command, Value::Null));
    }
    let empty = json!({});
    let cfg = py::get(policy, "environment", &empty)?;
    let name = path_name(artifact);
    let expected = if hex64(&name) {
        name
    } else {
        sha256_hex(&std::fs::read(artifact).map_err(|e| py::os_error(&e))?)
    };
    let nonce = format!("mw-baseline-{}:", uid());
    let empty_baseline = py::eq(&spec["baseline"], &s("empty"));
    let payload = text(&py::merge(cfg, json!({"empty": empty_baseline})))?;
    let mut tables = py::get(cfg, "counts", &empty)?.clone();
    if empty_baseline {
        let zeroed: Map<String, Value> = py::iterate(&tables)?
            .into_iter()
            .map(|k| (k.as_str().unwrap_or_default().to_string(), json!(0)))
            .collect();
        tables = Value::Object(zeroed);
    }
    let databases = if py::truthy(&tables) {
        json!({"fixture.sqlite": tables})
    } else {
        json!({})
    };
    let mut words = vec![
        s("/usr/local/bin/python3"),
        s("-ISBc"),
        s(&start()),
        s(&nonce),
        s(&expected),
        s(&payload),
    ];
    let (all, _) = split_items(&command, usize::MAX)?;
    words.extend(all);
    Ok((Value::Array(words), json!([nonce, expected, databases])))
}

/// `unwrap(token, text)`: the application output and its preparation evidence.
pub fn unwrap(token: &Value, output: &str) -> Result<(String, Map<String, Value>), Error> {
    if !py::truthy(token) {
        return Ok((output.to_string(), Map::new()));
    }
    let parts = py::iterate(token)?;
    let [nonce, expected, databases] = parts.as_slice() else {
        return Err(Error::raised("ValueError"));
    };
    let nonce = nonce.as_str().ok_or_else(|| Error::raised("TypeError"))?;
    // Docker may report host warnings on stderr before stdout. Preserve these
    // in the test log, and consume exactly one controller-issued observation.
    let (prefix, tail, found) = match output.split_once(nonce) {
        Some((p, t)) => (p, t, true),
        None => (output, "", false),
    };
    let (header, rest, newline) = match tail.split_once('\n') {
        Some((h, r)) => (h, r, true),
        None => (tail, "", false),
    };
    require(
        found && newline && (prefix.is_empty() || prefix.ends_with('\n')) && !rest.contains(nonce),
        FAILURE,
        "The protected starting-state probe did not finish.",
    )?;
    let observed = match py::json::loads_str(header) {
        Ok(v) => v,
        Err(py::json::Loads::Invalid(_)) => {
            return Err(Error::new(FAILURE, "Invalid starting-state report."));
        }
        // The probe prints `json.dumps` of its own observation, so this cannot occur in
        // practice. The command has already run: never hand the request to Python here.
        Err(py::json::Loads::Unrepresentable) => {
            return Err(Error::new(FAILURE, "Invalid starting-state report."));
        }
    };
    let Value::Object(fields) = &observed else {
        return Err(Error::new(FAILURE, ""));
    };
    if let Some(phase) = fields.get("failed") {
        py::hashable(phase)?;
        let message = match phase.as_str() {
            Some("source") => {
                "Verify the source archive, process count, user, network and temporary files."
            }
            Some("fixture") => "Check SQLite schema, seed, table names, row counts and integrity.",
            Some("repeat") => "Two independent fixture builds produced different contents.",
            _ => "Unexpected starting state.",
        };
        return Err(Error::new(FAILURE, message));
    }
    // Require the same independent facts on receipt, including the empty set.
    let rows = fields.get("databases").unwrap_or(&Value::Null);
    let ok = py::eq(fields.get("artifact").unwrap_or(&Value::Null), expected)
        && py::eq(fields.get("uid").unwrap_or(&Value::Null), &json!(65534))
        && py::eq(
            fields.get("interfaces").unwrap_or(&Value::Null),
            &json!(["lo"]),
        )
        && match (rows, databases) {
            (Value::Object(rows), Value::Object(dbs)) => {
                rows.len() == dbs.len() && rows.keys().all(|k| dbs.contains_key(k)) && {
                    let mut all = true;
                    for (name, row) in rows {
                        let Value::Object(r) = row else {
                            all = false;
                            break;
                        };
                        let counts = text(r.get("counts").unwrap_or(&Value::Null))?;
                        let want = text(dbs.get(name).ok_or_else(|| Error::raised("KeyError"))?)?;
                        if counts != want
                            || !hex64(&py::str(r.get("sha256").unwrap_or(&Value::Null)))
                        {
                            all = false;
                            break;
                        }
                    }
                    all
                }
            }
            (Value::Object(_), _) => return Err(Error::raised("AttributeError")),
            _ => false,
        };
    require(ok, FAILURE, "")?;
    let mut baseline = fields.clone();
    baseline.insert("id".into(), s(nonce));
    baseline.insert("probe".into(), s(&hash(&s(&start()))?));
    let mut preparation = Map::new();
    preparation.insert("baseline".into(), Value::Object(baseline));
    Ok((format!("{prefix}{rest}"), preparation))
}

/// Check the running synthetic service before the first journey.
pub fn browser(
    name: &str,
    instance: &str,
    artifact: &Path,
    policy: &Value,
) -> Result<Value, Error> {
    let spec = contract(policy)?;
    if !py::truthy(&spec["active"]) {
        return Ok(json!({}));
    }
    require(
        !py::truthy(&spec["missing"]) && py::eq(&spec["adapter"], &s("orchard")),
        FAILURE,
        "",
    )?;
    let target = json!({
        "container": name, "instance": instance, "id": name, "artifact": path_name(artifact),
        "plan": {"image": checks::PYTHON, "adapter": "orchard",
                 "expected": environments::orchard_counts()},
    });
    let actual = match environments::observe(&target, true) {
        Ok(v) => v,
        Err(e)
            if py::is_error(&e)
                || ["KeyError", "ValueError", "OSError", "IndexError"]
                    .iter()
                    .any(|cls| py::raised(&e, cls)) =>
        {
            return Err(Error::new(
                FAILURE,
                "The starting service could not be verified.",
            ));
        }
        Err(e) => return Err(e),
    };
    let baseline = py::merge(
        &actual,
        json!({"id": instance, "probe": hash(&s(&environments::probe()))?}),
    );
    Ok(json!({"baseline": baseline}))
}

/// A new browser instance must start where the verified journey started.
pub fn confirm_staging(proof: &Value, stage: &Value) -> Result<(), Error> {
    let spec = py::item(py::item(proof, "plan")?, "environment")?;
    if py::truthy(py::item(spec, "active")?) && py::eq(py::item(spec, "adapter")?, &s("orchard")) {
        let before = py::item(py::item(proof, "integrated")?, "baseline")?;
        let empty = json!({});
        let after = py::get(stage, "baseline", &empty)?;
        let ok = py::truthy(py::get(after, "id", &Value::Null)?) && {
            let id = py::item(after, "id")?;
            !py::eq(id, py::item(before, "id")?)
                && py::eq(after, &py::merge(before, json!({"id": id})))
        };
        require(ok, FAILURE, "Staging starting state changed.")?;
    }
    Ok(())
}

pub fn attach_commands(spec: &mut Value, policy: &Value) -> Result<(), Error> {
    let info = py::item(spec, "environment")?;
    let attach = py::truthy(py::item(info, "active")?)
        && !py::truthy(py::item(info, "missing")?)
        && !py::truthy(py::item(spec, "commands")?)
        && !py::truthy(py::item(spec, "remote")?)
        && py::get(policy, "static_only", &Value::Null)? == &Value::Bool(true);
    if attach {
        // A path-only assertion never launches a runtime, so exercise the declared
        // baseline independently. This cannot stand in for a missing product check.
        let code = "import os\nassert os.path.isfile('/input.tar')\nprint('baseline checked')";
        let command = json!({"id": CONTROL, "argv": ["python3", "-ISc", code],
                             "cases": ["baseline checked"]});
        match spec.get_mut("commands") {
            Some(Value::Array(items)) => items.push(command),
            _ => return Err(Error::raised("AttributeError")),
        }
    }
    Ok(())
}

pub fn observations(run: &Value) -> Result<Vec<Value>, Error> {
    let plan = py::item(run, "plan")?;
    if py::eq(
        py::item(py::item(plan, "environment")?, "adapter")?,
        &s("orchard"),
    ) {
        return Ok(vec![
            py::item(py::item(run, "integrated")?, "baseline")?.clone(),
        ]);
    }
    let mut commands = Vec::new();
    for cmd in py::iterate(py::item(plan, "commands")?)? {
        commands.push(py::item(&cmd, "id")?.clone());
    }
    let (mut records, _) = split_items(py::item(run, "tests")?, commands.len())?;
    let mut rules = Vec::new();
    for test in &records {
        rules.push(py::item(test, "rule")?.clone());
    }
    require(py::eq(&json!(rules), &json!(commands)), FAILURE, "")?;
    let groups = py::item(plan, "prd_checks")?;
    let Value::Object(groups) = groups else {
        return Err(Error::raised("AttributeError"));
    };
    for (key, group) in groups {
        if !py::truthy(py::item(group, "pending")?) {
            let cases = py::item(
                py::item(py::item(run, "prd_reviews")?, key)?,
                "observations",
            )?;
            let mut seen = Vec::new();
            for test in py::iterate(cases)? {
                seen.push(py::item(&test, "case")?.clone());
            }
            let mut suite = Vec::new();
            for case in py::iterate(py::item(group, "suite")?)? {
                suite.push(py::item(&case, "id")?.clone());
            }
            require(py::eq(&json!(seen), &json!(suite)), FAILURE, "")?;
            records.extend(py::iterate(cases)?);
        }
    }
    let route = py::get(plan, "execution", &Value::Null)?;
    if py::truthy(route) {
        let decision = hash(route)?;
        for test in &records {
            let empty = json!({});
            let evidence = py::get(test, "execution", &empty)?;
            let ok = py::eq(py::get(evidence, "decision", &Value::Null)?, &s(&decision))
                && py::get(evidence, "clean", &Value::Null)? == &Value::Bool(true)
                && py::eq(
                    py::get(evidence, "provider", &Value::Null)?,
                    py::item(route, "selected")?,
                )
                && py::eq(
                    py::get(evidence, "artifact", &Value::Null)?,
                    py::item(py::item(test, "baseline")?, "artifact")?,
                );
            require(ok, FAILURE, "")?;
        }
    }
    let mut out = Vec::new();
    for test in &records {
        out.push(py::get(test, "baseline", &Value::Null)?.clone());
    }
    Ok(out)
}

pub fn receipt(run: &Value) -> Result<Vec<u8>, Error> {
    let items = observations(run)?;
    let plan = py::item(run, "plan")?;
    let spec = py::item(plan, "environment")?;
    let probe = if py::eq(py::item(spec, "adapter")?, &s("orchard")) {
        environments::probe()
    } else {
        start()
    };
    let probe = s(&hash(&s(&probe))?);
    let mut ok = !items.is_empty() && !py::truthy(py::item(spec, "missing")?);
    if ok {
        for item in &items {
            if !(py::truthy(item)
                && py::eq(py::get(item, "probe", &Value::Null)?, &probe)
                && py::truthy(py::get(item, "id", &Value::Null)?))
            {
                ok = false;
                break;
            }
        }
    }
    if ok {
        let mut ids: Vec<Value> = Vec::new();
        for item in &items {
            let id = py::item(item, "id")?;
            py::hashable(id)?;
            if !ids.iter().any(|x| py::eq(x, id)) {
                ids.push(id.clone());
            }
        }
        ok = ids.len() == items.len();
    }
    if ok {
        let first = py::item(&items[0], "databases")?.clone();
        for item in &items {
            if !py::eq(py::item(item, "databases")?, &first) {
                ok = false;
                break;
            }
        }
    }
    require(ok, FAILURE, "")?;
    let manifest = py::item(run, "manifest")?;
    let body = json!({
        "project": py::item(run, "project")?, "candidate": py::item(run, "candidate")?,
        "verifier": py::item(run, "verifier")?, "artifact": py::item(manifest, "artifact")?,
        "policy": py::item(manifest, "policy")?, "key": py::item(run, "key")?,
        "run": py::item(run, "run")?, "plan": spec,
        "execution": py::get(plan, "execution", &Value::Null)?, "observations": items,
    });
    Ok(text(&body)?.into_bytes())
}

pub fn seal(c: &Store, run: &mut Value) -> Result<(), Error> {
    let info = py::item(py::item(run, "plan")?, "environment")?.clone();
    let Value::Object(mut record) = info.clone() else {
        return Err(Error::raised("TypeError"));
    };
    if py::truthy(py::item(&info, "active")?) {
        let reference = c.blob(&receipt(run)?)?;
        record.insert("receipt".into(), s(&reference));
        match run.get_mut("evidence") {
            Some(Value::Array(items)) => items.push(s(&reference)),
            Some(_) => return Err(Error::raised("AttributeError")),
            None => return Err(Error::raised("KeyError")),
        }
    }
    match run.get_mut("manifest") {
        Some(Value::Object(m)) => {
            m.insert("environment".into(), Value::Object(record));
        }
        Some(_) => return Err(Error::raised("TypeError")),
        None => return Err(Error::raised("KeyError")),
    }
    Ok(())
}

pub fn confirm(c: &Store, run: &Value, expected: &Value) -> Result<(), Error> {
    if !py::truthy(py::item(expected, "active")?) {
        return Ok(());
    }
    let empty = json!({});
    let info = py::get(py::item(run, "manifest")?, "environment", &empty)?;
    let reference = py::get(info, "receipt", &Value::Null)?;
    let plan = py::item(run, "plan")?;
    let ok = py::truthy(reference)
        && py::within(py::item(run, "evidence")?, reference)?
        && py::eq(info, &py::merge(expected, json!({"receipt": reference})))
        && py::eq(
            py::item(plan, "drivers")?,
            &s(&checks::driver_digest(&c.root)?),
        )
        && py::eq(py::get(plan, "environment", &Value::Null)?, expected)
        && {
            let h = reference
                .as_str()
                .ok_or_else(|| Error::raised("TypeError"))?;
            c.read_artifact(h)? == receipt(run)?
        };
    require(ok, FAILURE, "")
}

pub fn record(c: &Store, run: &Value, policy: &Value) -> Result<(), Error> {
    if !py::truthy(py::item(
        py::item(py::item(run, "plan")?, "environment")?,
        "active",
    )?) {
        return Ok(());
    }
    let passed = py::item(run, "passed");
    if py::eq(py::get(run, "reason", &Value::Null)?, &s(FAILURE)) || py::truthy(passed?) {
        let project = py::item(run, "project")?;
        let id = project
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "record id"))?;
        let data = json!({
            "project": project, "run": py::item(run, "run")?,
            "candidate": py::item(run, "candidate")?, "policy": hash(policy)?,
            "passed": py::item(run, "passed")?,
        });
        c.put(
            "environment_observation",
            id,
            data.as_object().unwrap_or(&Map::new()),
            None,
        )?;
    }
    Ok(())
}

pub fn failed(c: &Store, project: &Value) -> Result<bool, Error> {
    let Some(observation) =
        py::context_get(c, "environment_observation", py::item(project, "id")?)?
    else {
        return Ok(false);
    };
    Ok(py::truthy(&observation)
        && !py::truthy(py::item(&observation, "passed")?)
        && py::eq(
            py::item(&observation, "policy")?,
            &s(&hash(py::item(project, "policy")?)?),
        ))
}

/// Python's `except (Error, OSError, ValueError, TypeError, KeyError)` in `assess`.
fn evidence_missing(e: &Error) -> bool {
    py::is_error(e)
        || ["OSError", "ValueError", "TypeError", "KeyError"]
            .iter()
            .any(|cls| py::raised(e, cls))
}

/// A plan describes a possibility. Only the current integrated proof can establish it.
pub fn assess(c: &mut Store, project: &Value) -> Result<Value, Error> {
    let policy = py::item(project, "policy")?;
    let info = contract(policy)?;
    let evidence = info.as_object().cloned().unwrap_or_default();
    let res = |state: &str, reason: &str, owner: &str, step: &str| {
        result(state, &s(reason), owner, step, evidence.clone())
    };
    if py::eq(&info["mode"], &s("disabled")) {
        return Ok(res(
            "restricted",
            "environment_disabled",
            "none",
            "No starting state certified. Keep all existing sandbox and verification limits.",
        ));
    }
    if !py::truthy(&info["active"]) {
        return Ok(res(
            "restricted",
            "environment_not_requested",
            "none",
            "No local fixture declared. Identify any stateful journeys before relying on them.",
        ));
    }
    if py::truthy(&info["missing"]) {
        return Ok(res(
            "blocked",
            FAILURE,
            "agent",
            "Inspect environment.plan. Propose a qualified disposable adapter for the missing requirements.",
        ));
    }
    let route = execution::resolve(c, project, None)?;
    if let Some(route) = &route
        && py::truthy(route)
        && !py::truthy(py::item(route, "selected")?)
    {
        return Ok(res(
            "blocked",
            "environment_executor_missing",
            "agent",
            "Inspect execution.plan and propose a qualified worker within the current limits.",
        ));
    }
    if failed(c, project)? {
        return Ok(res(
            "blocked",
            "environment_failed",
            "agent",
            "Inspect the starting-state failure, repair the fixture and run check.run with fresh=true.",
        ));
    }
    let binding = py::context_get(c, "verified", py::item(project, "id")?)?.unwrap_or(json!({}));
    if py::truthy(&binding) {
        match verified(c, project, policy, &binding, &info) {
            Ok(Some(v)) => return Ok(v),
            Ok(None) => {}
            Err(e) if e.code != FALLBACK && evidence_missing(&e) => {
                return Ok(res(
                    "blocked",
                    "environment_evidence_missing",
                    "agent",
                    "Restore the verified evidence or recheck the exact revision.",
                ));
            }
            Err(e) => return Err(e),
        }
    }
    Ok(res(
        "unknown",
        "environment_unproven",
        "agent",
        "Exercise the requested starting state with check.run and verify the integrated revision.",
    ))
}

/// The `try` block of `assess`: a result when the binding proves the current revision.
fn verified(
    c: &mut Store,
    project: &Value,
    policy: &Value,
    binding: &Value,
    info: &Value,
) -> Result<Option<Value>, Error> {
    let evidence = info.as_object().cloned().unwrap_or_default();
    let proof = c.need_value("verification", py::item(binding, "verification")?)?;
    let manifest = py::item(&proof, "manifest")?;
    let ticket = c.need_value("ticket", py::item(&proof, "ticket")?)?;
    let current = py::truthy(py::item(&proof, "passed")?)
        && py::eq(py::item(&proof, "project")?, py::item(project, "id")?)
        && py::eq(py::item(&proof, "verifier")?, &s(&c.instance))
        && py::eq(
            py::item(
                &c.need_value("proof", py::item(binding, "candidate")?)?,
                "run",
            )?,
            py::item(&proof, "run")?,
        )
        && py::eq(py::item(&proof, "run")?, py::item(binding, "verification")?)
        && py::eq(
            py::item(&proof, "candidate")?,
            py::item(binding, "candidate")?,
        )
        && py::eq(py::item(manifest, "policy")?, &s(&hash(policy)?))
        && py::eq(py::item(manifest, "intent")?, &knowledge_pins(c, &ticket)?)
        && {
            let pins = py::item(manifest, "pins")?;
            let bound = py::item(binding, "pins")?;
            py::eq(pins, bound) && py::eq(bound, &delivery_heads(project)?)
        };
    if !current {
        return Ok(None);
    }
    let route = execution::resolve(c, project, Some(&ticket))?;
    let planned = py::get(py::item(&proof, "plan")?, "execution", &Value::Null)?;
    let changed = !py::eq(planned, route.as_ref().unwrap_or(&Value::Null))
        || match &route {
            Some(r) if py::truthy(r) => !py::truthy(py::item(r, "selected")?),
            _ => false,
        };
    if changed {
        return Ok(Some(result(
            "blocked",
            &s("environment_executor_changed"),
            "agent",
            "Recheck the current execution decision and verify the revision again.",
            evidence,
        )));
    }
    confirm(c, &proof, info)?;
    let mut evidence = evidence;
    evidence.insert(
        "receipt".into(),
        py::item(py::item(manifest, "environment")?, "receipt")?.clone(),
    );
    evidence.insert("run".into(), py::item(&proof, "run")?.clone());
    evidence.insert("observed".into(), py::item(&proof, "start")?.clone());
    Ok(Some(result(
        "ready",
        &s("environment_verified"),
        "none",
        "Check the starting state again for each fresh run.",
        evidence,
    )))
}

// Calls into modules that are not in Rust yet.

/// `knowledge.pins(c, ticket)`.
fn knowledge_pins(c: &mut Store, ticket: &Value) -> Result<Value, Error> {
    super::knowledge::pins(c, ticket, None)
}

/// `delivery.heads(project)`.
fn delivery_heads(_project: &Value) -> Result<Value, Error> {
    Err(crate::pending("delivery.heads"))
}
