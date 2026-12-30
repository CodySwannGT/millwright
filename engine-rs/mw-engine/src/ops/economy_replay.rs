//! `engine/economy_replay.py`: portable protected comparisons. Candidate code only runs inside a
//! networkless workload. Helpers only (no `HANDLERS` entry of its own): `economy.handle` serves
//! `reproduce` and `diagnostic.*` through `handle`; `delivery` calls `gate` and `observe`.
//!
//! The probe (`engine/economy_probe.py`) and its peer (`engine/economy_peer.py`) run inside the
//! containers: they are payloads and stay Python, read and shipped as files.
//!
//! Calls into modules not in Rust yet are `pending`: `replay_bundle.export`, `.load`,
//! `.environment`, `.validate` and `.THRESHOLD`, and `knowledge.git` (`snapshot`).
//!
//! `reproduce` records `seconds` from the monotonic clock, as Python's `time.monotonic()`.
//! Probe output that Python parses but Rust cannot hold exactly (`NaN`, `Infinity`, integers beyond
//! 64 bits, nesting beyond the recursion limit) counts as an invalid sample: the containers have
//! already run, so the request cannot go back to Python. With `NaN` or `Infinity` Python reaches
//! the same verdict (its `canonical(data)` raises ValueError inside the caught block).

use super::delivery_checks::{PYTHON, RUNTIME, cmd, tar};
use crate::py;
use crate::pylib::random::Random;
use crate::pylib::statistics;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, now, require, uid};
use serde_json::{Map, Value, json};
use std::time::Instant;

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::value::getitem(v, key)
}

fn get(v: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_opt(v, key)?.cloned().unwrap_or(default))
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn canon(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

fn strings(args: &[&str]) -> Vec<String> {
    args.iter().map(|s| (*s).to_string()).collect()
}

/// `c.read(h)`: `re.fullmatch` raises TypeError for anything but a string.
fn read(c: &Store, h: &Value) -> Result<Vec<u8>, Error> {
    match h {
        Value::String(s) => c.read_artifact(s),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `x in d.values()` (AttributeError unless `d` is a dict).
fn in_values(d: &Value, x: &Value) -> Result<bool, Error> {
    match d {
        Value::Object(m) => Ok(m.values().any(|v| py::eq(v, x))),
        _ => Err(Error::raised("AttributeError")),
    }
}

/// `d.values()` as a list (AttributeError unless `d` is a dict).
fn values(d: &Value) -> Result<Vec<Value>, Error> {
    match d {
        Value::Object(m) => Ok(m.values().cloned().collect()),
        _ => Err(Error::raised("AttributeError")),
    }
}

fn engine_file(c: &Store, name: &str) -> Result<Vec<u8>, Error> {
    std::fs::read(c.root.join("engine").join(name)).map_err(|e| py::value::os_error(&e))
}

/// `re.fullmatch("[0-9a-f]{40,64}", s)` (TypeError for anything but a string).
fn commit_like(v: &Value) -> Result<bool, Error> {
    let Value::String(s) = v else {
        return Err(Error::raised("TypeError"));
    };
    Ok((40..=64).contains(&s.len()) && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')))
}

// ---- Calls into modules that are not in Rust yet.

/// `replay_bundle.export(c, a)`.
fn bundle_export(_c: &mut Store, _a: &Value) -> Result<Value, Error> {
    Err(crate::pending("replay_bundle.export"))
}

/// `replay_bundle.load(c, a)`: the comparison spec and its origin.
fn bundle_load(_c: &mut Store, _a: &Value) -> Result<(Value, Value), Error> {
    Err(crate::pending("replay_bundle.load"))
}

/// `replay_bundle.environment(c)`.
fn bundle_environment(_c: &Store) -> Result<Value, Error> {
    Err(crate::pending("replay_bundle.environment"))
}

/// `replay_bundle.validate(recipe, diag)`.
fn bundle_validate(_recipe: &Value, _diag: &Value) -> Result<(), Error> {
    Err(crate::pending("replay_bundle.validate"))
}

/// `replay_bundle.THRESHOLD`.
fn bundle_threshold() -> Result<Value, Error> {
    Err(crate::pending("replay_bundle.THRESHOLD"))
}

/// `knowledge.git(path, *args, binary=...)`.
fn knowledge_git(_path: &Value, _args: &[&str], _binary: bool) -> Result<Vec<u8>, Error> {
    Err(crate::pending("knowledge.git"))
}

// ---- The module.

/// `snapshot(c, path, sha)`: the candidate's `checkout.py` at one commit, as a stored blob.
pub fn snapshot(c: &Store, path: &Value, sha: &Value) -> Result<Value, Error> {
    require(commit_like(sha)?, "expected_commit", "")?;
    let sha = sha.as_str().unwrap_or_default();
    let object = format!("{sha}:checkout.py");
    let size = knowledge_git(path, &["cat-file", "-s", &object], false)?;
    let size = String::from_utf8_lossy(&size);
    let size: i64 = crate::pylib::text::strip(&size)
        .parse()
        .map_err(|_| Error::raised("ValueError"))?;
    require(size <= 2 << 20, "input_limit", "")?;
    let data = knowledge_git(path, &["cat-file", "blob", &object], true)?;
    Ok(json!(c.blob(&data)?))
}

/// `except (KeyError, TypeError, ValueError, IndexError, ZeroDivisionError)`.
fn invalid_sample(e: &Error) -> bool {
    [
        "KeyError",
        "TypeError",
        "ValueError",
        "IndexError",
        "ZeroDivisionError",
    ]
    .iter()
    .any(|cls| py::raised(e, cls))
        || e.exception.as_deref() == Some("StatisticsError")
}

/// `collect(c, source, probe, peer, recipe)`: one arm in a networkless pair of containers. The
/// only shared resource is the network namespace of a container started with no interfaces
/// except loopback. The reviewer owns all persistent state.
pub fn collect(
    c: &mut Store,
    source: &Value,
    probe: &Value,
    peer: &Value,
    recipe: &Value,
) -> Result<Value, Error> {
    let payload = tar(&[
        ("checkout.py".to_string(), 0o444, read(c, source)?),
        ("peer.py".to_string(), 0o444, read(c, peer)?),
    ])?;
    let driver = tar(&[("probe.py".to_string(), 0o444, read(c, probe)?)])?;
    let container = format!("mw-probe-{}", uid());
    let app = format!("mw-app-{}", uid());
    let network = format!("--network=container:{app}");
    let runtime: Vec<String> = RUNTIME
        .iter()
        .map(|x| {
            if *x == "--network=none" {
                network.clone()
            } else {
                (*x).to_string()
            }
        })
        .collect();
    let recipe_text = canon(recipe)?;
    c.unlock()?;
    let mut diagnostics = Map::new();
    let attempt = (|| -> Result<(i64, String), Error> {
        let mut run = strings(&["docker", "run", "--rm", "--name", &app]);
        run.extend(RUNTIME.iter().map(|s| (*s).to_string()));
        run.extend(strings(&["-d", PYTHON, "sleep", "150"]));
        cmd(&run, b"", 60.0, None, true, None)?;
        cmd(
            &strings(&["docker", "exec", "-i", &app, "tar", "xf", "-", "-C", "/tmp"]),
            &payload,
            60.0,
            None,
            true,
            None,
        )?;
        cmd(
            &strings(&["docker", "exec", "-d", &app, "python3", "/tmp/peer.py"]),
            b"",
            60.0,
            None,
            true,
            None,
        )?;
        let mut probe_run = strings(&["docker", "run", "--rm", "--name", &container]);
        probe_run.extend(runtime.iter().cloned());
        probe_run.extend(strings(&[
            "-i",
            PYTHON,
            "sh",
            "-ec",
            "cd /tmp && tar xf - && python3 probe.py \"$1\"",
            "--",
            &recipe_text,
        ]));
        cmd(
            &probe_run,
            &driver,
            90.0,
            None,
            false,
            Some(&mut diagnostics),
        )
    })();
    // `finally`: remove both containers, then take the lock again, whatever happened.
    let removed = cmd(
        &strings(&["docker", "rm", "-f", &container, &app]),
        b"",
        60.0,
        None,
        false,
        None,
    );
    let locked = c.lock();
    locked?;
    removed?;
    let (code, out) = attempt?;
    let log_digest = || dig(&json!(out));
    let mut sample = if code != 0 {
        json!({"valid": false, "error": "probe_failed", "log_digest": log_digest()?})
    } else {
        let assessed = match py::json::loads_str(&out) {
            Ok(data) => assess(c, &data, recipe),
            Err(py::json::Loads::Invalid(name)) => Err(Error::raised(name)),
            // Python parses these; see the module notes.
            Err(py::json::Loads::Unrepresentable) => Err(Error::raised("ValueError")),
        };
        match assessed {
            Ok(v) => v,
            Err(e) if invalid_sample(&e) => {
                json!({"valid": false, "error": "invalid_sample", "log_digest": log_digest()?})
            }
            Err(e) => return Err(e),
        }
    };
    if !diagnostics.is_empty() {
        sample["stderr"] = Value::Object(diagnostics);
    }
    Ok(sample)
}

/// `stats(values)`: count, median, 95th percentile and population standard deviation.
pub fn stats(values: &[Value]) -> Result<Value, Error> {
    let median = py::median(values)?;
    let mut sorted = values.to_vec();
    for pair in sorted.windows(2) {
        py::ordering(&pair[1], &pair[0])?;
    }
    py::sort_by_key(&mut sorted, Value::clone);
    let index = (0.95 * sorted.len() as f64).ceil() as i64 - 1;
    let p95 = if index < 0 {
        sorted.last()
    } else {
        sorted.get(index as usize)
    }
    .cloned()
    .ok_or_else(|| Error::raised("IndexError"))?;
    let sd = statistics::pstdev(values)?;
    Ok(json!({"n": values.len(), "median": median, "p95": p95, "sd": sd}))
}

/// `sum(100 + i for i in items)`.
fn cart_total(items: &Value) -> Result<Value, Error> {
    let mut each = Vec::new();
    for i in py::iterate(items)? {
        each.push(py::add(&json!(100), &i)?);
    }
    py::sum(each.iter())
}

/// `len(x)` (TypeError for numbers, bools and None).
fn length(v: &Value) -> Result<usize, Error> {
    match v {
        Value::Array(a) => Ok(a.len()),
        Value::Object(m) => Ok(m.len()),
        Value::String(s) => Ok(s.chars().count()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `sorted(items)`.
fn sorted(items: &Value) -> Result<Vec<Value>, Error> {
    let mut v = py::iterate(items)?;
    for pair in v.windows(2) {
        py::ordering(&pair[1], &pair[0])?;
    }
    py::sort_by_key(&mut v, Value::clone);
    Ok(v)
}

/// `settled(row, buyers, items, fault, declined=...)`: count a payment only if the order, retry
/// log and final callback all agree.
pub fn settled(
    row: &Value,
    buyers: &[Value],
    items: &Value,
    fault: &Value,
    declined: bool,
) -> Result<bool, Error> {
    let total = cart_total(items)?;
    let cart = py::repr(&Value::Array(sorted(items)?));
    let repeats = if is(fault, "timeout") { 2 } else { 1 };
    let mut attempts = Vec::new();
    for key in buyers {
        for _ in 0..repeats {
            attempts.push(json!([key, fault]));
        }
    }
    if declined {
        attempts.push(json!(["decline", "decline"]));
    }
    let n = buyers.len();
    let product = json!((length(items)? * n) as i64);
    let ok = at(row, "inventory_ok")? == &json!(true)
        && py::eq(at(row, "reservations")?, &product)
        && py::eq(
            at(row, "orders")?,
            &Value::Array(buyers.iter().map(|k| json!([k, total, cart])).collect()),
        )
        && py::eq(
            at(row, "effects")?,
            &Value::Array(buyers.iter().map(|k| json!([k, total])).collect()),
        )
        && py::eq(
            at(row, "callbacks")?,
            &Value::Array(buyers.iter().map(|k| json!([k, 2, "paid"])).collect()),
        )
        && py::eq(at(row, "paid")?, &json!(n))
        && py::eq(at(row, "tries")?, &json!(attempts.len()))
        && py::eq(at(row, "attempts")?, &Value::Array(attempts));
    Ok(ok)
}

/// `last_item_settled(row)`: two buyers raced for the last item; exactly one paid.
pub fn last_item_settled(row: &Value) -> Result<bool, Error> {
    let outcomes = py::iterate(at(row, "samples")?)?;
    let mut keys = Vec::new();
    for s in &outcomes {
        keys.push(at(s, "key")?.clone());
    }
    if !py::eq(&Value::Array(keys), &json!(["1", "2"])) {
        return Ok(false);
    }
    let mut winner = Vec::new();
    for s in &outcomes {
        if py::eq(at(s, "actual")?, &json!(101)) {
            winner.push(at(s, "key")?.clone());
        }
    }
    if winner.len() != 1 {
        return Ok(false);
    }
    let mut sold_out = 0;
    for s in &outcomes {
        sold_out += usize::from(is(at(s, "actual")?, "sold out"));
    }
    Ok(sold_out == 1 && settled(row, &winner, &json!([1]), &json!("timeout"), false)?)
}

/// `range(v)`: an int (or bool); TypeError otherwise.
fn range_of(v: &Value) -> Result<i64, Error> {
    match v {
        Value::Bool(b) => Ok(i64::from(*b)),
        Value::Number(n) => n.as_i64().ok_or_else(|| {
            if n.is_f64() {
                Error::raised("TypeError")
            } else {
                Error::new(FALLBACK, "integer beyond 64 bits")
            }
        }),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `random.Random(seed).sample(range(256), size)`.
fn sample(seed: &Value, size: &Value) -> Result<Value, Error> {
    let mut rng = match seed {
        Value::Bool(b) => Random::from_int(i128::from(*b)),
        Value::Number(n) => match n.as_i64() {
            Some(i) => Random::from_int(i128::from(i)),
            None if n.is_f64() => Random::from_float(n.as_f64().unwrap_or(0.0)),
            None => return Err(Error::new(FALLBACK, "integer beyond 64 bits")),
        },
        // `random.seed` accepts str too, but a str seed never reaches here: `seed + run` would
        // have raised TypeError first.
        _ => return Err(Error::raised("TypeError")),
    };
    let k = match size {
        Value::Bool(b) => i64::from(*b),
        Value::Number(n) => match n.as_i64() {
            Some(i) => i,
            None => {
                let f = n.as_f64().unwrap_or(f64::NAN);
                // `0 <= k <= n` first, then `[None] * k` refuses a float.
                if (0.0..=256.0).contains(&f) {
                    return Err(Error::raised("TypeError"));
                }
                return Err(Error::raised("ValueError"));
            }
        },
        _ => return Err(Error::raised("TypeError")),
    };
    if !(0..=256).contains(&k) {
        return Err(Error::raised("ValueError"));
    }
    Ok(json!(rng.sample_range(256, k as u64)))
}

/// `str(tuple)` of scalar values.
fn tuple_str(items: &[Value]) -> String {
    let parts: Vec<String> = items.iter().map(py::repr).collect();
    if parts.len() == 1 {
        format!("({},)", parts[0])
    } else {
        format!("({})", parts.join(", "))
    }
}

/// `x % 2 == 0` for an int, bool or float.
fn even(v: &Value) -> Result<bool, Error> {
    match py::Num::of(v)? {
        py::Num::Int(i) => Ok(py::modulo(i, 2) == 0),
        py::Num::Float(f) => {
            let r = f - 2.0 * (f / 2.0).floor();
            Ok(r == 0.0)
        }
    }
}

/// `assess(c, data, recipe)`: the probe's measurements checked against the recipe.
pub fn assess(c: &Store, data: &Value, recipe: &Value) -> Result<Value, Error> {
    let mut errors: i64 = 0;
    let (mut batches, mut original) = (true, true);
    let mut groups: Map<String, Value> = Map::new();
    let cases = at(data, "cases")?;
    let mut expected: Vec<Vec<Value>> = Vec::new();
    let sizes = py::iterate(at(recipe, "sizes")?)?;
    for size in &sizes {
        for d in py::iterate(at(recipe, "latencies")?)? {
            for (w, n) in [(false, 1), (true, 1), (false, 2), (true, 2)] {
                for r in 0..range_of(at(recipe, "runs")?)?.max(0) {
                    let key = vec![size.clone(), d.clone(), json!(w), json!(n), json!(r)];
                    for k in &key {
                        py::value::hashable(k)?;
                    }
                    if !expected.iter().any(|e| py::eq(&json!(e), &json!(key))) {
                        expected.push(key);
                    }
                }
            }
        }
    }
    for row in py::iterate(cases)? {
        let (size, delay, warm, n) = (
            at(&row, "size")?.clone(),
            at(&row, "delay")?.clone(),
            at(&row, "warm")?.clone(),
            at(&row, "threads")?.clone(),
        );
        let run = at(&row, "run")?.clone();
        let key = vec![size.clone(), delay, warm, n.clone(), run.clone()];
        for k in &key {
            py::value::hashable(k)?;
        }
        let Some(found) = expected.iter().position(|e| py::eq(&json!(e), &json!(key))) else {
            return Err(Error::raised("ValueError"));
        };
        expected.remove(found);
        let seed = py::add(at(recipe, "seed")?, &run)?;
        if !py::eq(at(&row, "items")?, &sample(&seed, &size)?) {
            return Err(Error::raised("ValueError"));
        }
        let items = at(&row, "items")?;
        let total = cart_total(items)?;
        let ok = (|| -> Result<bool, Error> {
            let mut unique: Vec<Value> = Vec::new();
            for i in py::iterate(items)? {
                py::value::hashable(&i)?;
                if !unique.iter().any(|u| py::eq(u, &i)) {
                    unique.push(i);
                }
            }
            if !py::eq(&json!(unique.len()), &size) {
                return Ok(false);
            }
            if !is(at(at(&row, "decline")?, "actual")?, "declined") {
                return Ok(false);
            }
            if !py::eq(at(at(&row, "repeat")?, "actual")?, &total) {
                return Ok(false);
            }
            let fault = if even(&run)? { "timeout" } else { "ok" };
            if !is(at(&row, "fault")?, fault) {
                return Ok(false);
            }
            let mut keys = Vec::new();
            for s in py::iterate(at(&row, "samples")?)? {
                keys.push(at(&s, "key")?.clone());
            }
            let buyers: Vec<Value> = (0..range_of(&n)?.max(0))
                .map(|j| json!(j.to_string()))
                .collect();
            if !py::eq(&Value::Array(keys), &Value::Array(buyers)) {
                return Ok(false);
            }
            let buyers: Vec<Value> = (0..range_of(&n)?.max(0))
                .map(|j| json!(j.to_string()))
                .collect();
            settled(&row, &buyers, items, at(&row, "fault")?, true)
        })()?;
        if !ok {
            errors += 1;
        }
        let group_key = tuple_str(&key[..4]);
        for s in py::iterate(at(&row, "samples")?)? {
            let wrong = !py::eq(at(&s, "actual")?, &total) || !py::eq(at(&s, "stock_rows")?, &size);
            errors += i64::from(wrong);
            batches &= py::eq(at(&s, "queries")?, &json!(1));
            original &= py::eq(at(&s, "queries")?, &size);
            if !groups.contains_key(&group_key) {
                groups.insert(
                    group_key.clone(),
                    json!({"latency": [], "queries": [], "stock_rows": [], "sql_ms": []}),
                );
            }
            let stock_rows = at(&s, "stock_rows")?.clone();
            let sql_ms = at(&s, "sql_ms")?.clone();
            let elapsed = at(&s, "elapsed_ms")?.clone();
            let queries = at(&s, "queries")?.clone();
            let group = &mut groups[&group_key];
            for (name, v) in [
                ("stock_rows", stock_rows),
                ("sql_ms", sql_ms),
                ("latency", elapsed),
                ("queries", queries),
            ] {
                if let Some(Value::Array(seq)) = group.get_mut(name) {
                    seq.push(v);
                }
            }
        }
    }
    let last = last_item_settled(at(data, "last_item")?)?
        && py::eq(at(data, "overlap")?, &json!(["101", "sold out"]))
        && py::eq(at(data, "charged")?, &json!(1));
    errors += i64::from(!last);
    let valid = expected.is_empty() && errors == 0;
    let largest = py::extreme(sizes.iter(), true)?.clone();
    let latencies = py::iterate(at(recipe, "latencies")?)?;
    let slowest = py::extreme(latencies.iter(), true)?.clone();
    let wanted = tuple_str(&[largest, slowest, json!(false), json!(1)]);
    let timings = at(
        groups
            .get(&wanted)
            .ok_or_else(|| Error::raised("KeyError"))?,
        "latency",
    )?
    .clone();
    let valid = valid && py::eq(at(data, "interfaces")?, &json!(["lo"]));
    let interfaces = at(data, "interfaces")?.clone();
    let raw = c.blob(canon(data)?.as_bytes())?;
    let large = stats(timings.as_array().map_or(&[][..], Vec::as_slice))?;
    let mut versions = Vec::new();
    for k in ["python", "sqlite", "arch"] {
        versions.push(at(data, k)?.clone());
    }
    let mut summary = Map::new();
    for (k, group) in &groups {
        let mut named = Map::new();
        if let Value::Object(g) = group {
            for (name, seq) in g {
                named.insert(
                    name.clone(),
                    stats(seq.as_array().map_or(&[][..], Vec::as_slice))?,
                );
            }
        }
        summary.insert(k.clone(), Value::Object(named));
    }
    Ok(json!({
        "valid": valid, "interfaces": interfaces, "errors": errors, "single": batches,
        "per_item": original, "raw": raw, "large": large, "versions": versions,
        "groups": summary,
    }))
}

/// `handle(c, op, a)`, reached through `economy.handle` for `reproduce` and `diagnostic.*`.
pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    if op == "diagnostic.export" {
        return bundle_export(c, a);
    }
    if op == "diagnostic.followup" {
        let comp = c.need_value("comparison", at(a, "bundle")?)?;
        let id = at(&comp, "id")?.clone();
        let latest = py::context_get(c, "replay_status", &id)?.unwrap_or(json!({}));
        let local = at(&comp, "state")?.clone();
        let fallback = at(&comp, "exposure")?.clone();
        let exposure = get(&latest, "exposure", fallback)?;
        let mut observations = Vec::new();
        for v in c.all("replay_outcome")? {
            if py::eq(at(&v, "bundle")?, &id) {
                observations.push(v);
            }
        }
        return Ok(json!({
            "bundle": id, "local": local, "exposure": exposure, "observations": observations,
        }));
    }
    if op == "diagnostic.capture" {
        return capture(c, a);
    }
    reproduce(c, op, a)
}

/// `diagnostic.capture`: a minimized stock diagnostic.
fn capture(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let t = c.need_value("ticket", at(a, "ticket")?)?;
    let mut sample_ok = true;
    for k in ["size", "queries", "count"] {
        let v = at(a, k)?;
        let ok = match v {
            Value::Number(n) if !n.is_f64() => {
                n.as_i64().is_some_and(|i| 0 < i && i <= 1_000_000_000)
            }
            _ => false,
        };
        if !ok {
            sample_ok = false;
            break;
        }
    }
    require(sample_ok, "invalid_sample", "")?;
    let release_ok = {
        let Value::String(r) = at(a, "release")? else {
            return Err(Error::raised("TypeError"));
        };
        let n = r.chars().count();
        (1..=80).contains(&n)
            && r.bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
    };
    let ok = release_ok && commit_like(at(a, "revision")?)?;
    require(ok, "invalid_release", "")?;
    let mut data = Map::new();
    for k in ["ticket", "release", "revision", "count", "size", "queries"] {
        data.insert(k.into(), at(a, k)?.clone());
    }
    let data = Value::Object(data);
    let release = c.need_value("release", at(a, "release")?)?;
    let ok = py::eq(at(&release, "project")?, at(&t, "project")?)
        && in_values(at(at(&release, "manifest")?, "pins")?, at(a, "revision")?)?;
    require(ok, "wrong_revision", "")?;
    let id = dig(&data)?;
    if let Some(found) = c.get("diagnostic", &id)?
        && py::truthy(&found)
    {
        return Ok(found);
    }
    let record = py::merge(
        &data,
        json!({"project": at(&t, "project")?, "actor": c.actor, "operation": "stock lookup"}),
    );
    c.put("diagnostic", &id, record.as_object().expect("dict"), None)
}

/// `reproduce`, `diagnostic.replay` or a rerun of a recorded bundle: an independent paired
/// checkout replay.
fn reproduce(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    let mut origin = Value::Null;
    let spec;
    if op == "diagnostic.replay" {
        let (s, o) = bundle_load(c, a)?;
        spec = s;
        origin = o;
    } else if a.get("bundle").is_some() {
        let only = a.as_object().is_some_and(|m| m.len() == 1);
        require(only, "immutable_bundle", "")?;
        let previous = c.need_value("comparison", at(a, "bundle")?)?;
        spec = at(&previous, "spec")?.clone();
        let environment = get(&previous, "environment", Value::Null)?;
        require(
            py::eq(&environment, &bundle_environment(c)?),
            "environment_changed",
            "",
        )?;
        let ok = is(at(&spec, "image")?, PYTHON)
            && py::eq(
                at(&spec, "probe")?,
                &json!(sha256_hex(&engine_file(c, "economy_probe.py")?)),
            );
        require(ok, "environment_changed", "")?;
    } else {
        let diag = c.need_value("diagnostic", at(a, "diagnostic")?)?;
        let project = c.need_value("project", at(&diag, "project")?)?;
        let name = get(a, "repo", json!("app"))?;
        let path = py::value::getitem_value(at(&project, "mirrors")?, &name)?.clone();
        let t = c.need_value("ticket", at(&diag, "ticket")?)?;
        let cand = c.need_value("candidate", at(&t, "candidate")?)?;
        let ok = py::eq(
            at(a, "candidate")?,
            py::value::getitem_value(at(&cand, "pins")?, &name)?,
        ) && py::eq(
            at(a, "base")?,
            py::value::getitem_value(at(&cand, "bases")?, &name)?,
        );
        require(ok, "stale_comparison", "")?;
        let refs = json!({
            "affected": at(&diag, "revision")?, "base": at(a, "base")?,
            "candidate": at(a, "candidate")?,
        });
        let recipe = json!({
            "sizes": get(a, "sizes", json!([1, 10, 17, 40]))?,
            "latencies": get(a, "latencies", json!([0, 1]))?,
            "runs": get(a, "runs", json!(3))?,
            "seed": get(a, "seed", json!(71))?,
        });
        bundle_validate(&recipe, &diag)?;
        let probe = c.blob(&engine_file(c, "economy_probe.py")?)?;
        let peer = c.blob(&engine_file(c, "economy_peer.py")?)?;
        let mut source = Map::new();
        if let Value::Object(r) = &refs {
            for (k, sha) in r {
                source.insert(k.clone(), snapshot(c, &path, sha)?);
            }
        }
        spec = json!({
            "diagnostic": diag, "refs": refs, "image": PYTHON, "recipe": recipe,
            "probe": probe, "peer": peer, "source": source, "threshold": bundle_threshold()?,
        });
    }
    // Python's time.monotonic(): the measured duration is recorded as it is.
    let started = Instant::now();
    let bid = uid();
    let independent = py::truthy(&origin);
    let kind = if independent {
        "independent_replay"
    } else {
        "comparison"
    };
    let env = bundle_environment(c)?;
    let running = json!({"spec": spec, "state": "running", "origin": origin, "environment": env});
    c.put(kind, &bid, running.as_object().expect("dict"), None)?;
    let mut samples: Vec<Value> = Vec::new();
    let arms = (|| -> Result<(), Error> {
        for order in [
            ["affected", "base", "candidate"],
            ["candidate", "base", "affected"],
        ] {
            for arm in order {
                let source = py::value::getitem(at(&spec, "source")?, arm)?;
                let result = collect(
                    c,
                    source,
                    at(&spec, "probe")?,
                    at(&spec, "peer")?,
                    at(&spec, "recipe")?,
                )?;
                samples.push(py::merge(&result, json!({"arm": arm})));
            }
        }
        Ok(())
    })();
    match arms {
        Ok(()) => {}
        Err(ex) if py::is_error(&ex) => {
            samples.push(json!({"error": ex.code, "valid": false}));
        }
        Err(ex) => return Err(ex),
    }
    let d = at(&spec, "diagnostic")?;
    let proved = proved(&samples, d)?;
    let evidence: Vec<Value> = samples
        .iter()
        .filter_map(|s| s.get("raw").cloned())
        .collect();
    let evaluator = at(&env, "verifier")?.clone();
    let rerun = if independent {
        let sha = at(&origin, "sha256")?;
        let Value::String(sha) = sha else {
            return Err(Error::raised("TypeError"));
        };
        format!("millwright diagnostic replay --file PATH --sha256 {sha}")
    } else {
        format!("millwright reproduce '{{\"bundle\":\"{bid}\"}}'")
    };
    let record = json!({
        "environment": env, "origin": origin, "spec": spec, "samples": samples,
        "seconds": started.elapsed().as_secs_f64(), "reviewer": c.actor,
        "independent_evaluator": evaluator,
        "state": if proved { "verified_locally" } else { "unresolved" },
        "exposure": "pending", "evidence": evidence, "spent_usd": 0, "rerun": rerun,
        "limits": "SQLite and deterministic round-trip latency. Independent container for fixtures, databases, timing and counts. Local test payments only.",
    });
    c.put(kind, &bid, record.as_object().expect("dict"), None)
}

/// The comparison proves the fix: six valid arms, a per-item diagnostic, one query for the
/// candidate, and a candidate median at least 20% below both other arms in each order.
fn proved(samples: &[Value], d: &Value) -> Result<bool, Error> {
    if samples.len() != 6 {
        return Ok(false);
    }
    for s in samples {
        if !py::truthy(at(s, "valid")?) {
            return Ok(false);
        }
    }
    let ok = py::lt(&json!(1), at(d, "size")?)?
        && py::eq(at(d, "queries")?, at(d, "size")?)
        && py::lt(&json!(1), at(d, "count")?)?;
    if !ok {
        return Ok(false);
    }
    for s in samples {
        let check = if is(at(s, "arm")?, "candidate") {
            at(s, "single")?
        } else {
            at(s, "per_item")?
        };
        if !py::truthy(check) {
            return Ok(false);
        }
    }
    let median =
        |i: usize| -> Result<Value, Error> { Ok(at(at(&samples[i], "large")?, "median")?.clone()) };
    for (j, pair) in [(2usize, [0usize, 1]), (3, [4, 5])] {
        let mine = median(j)?;
        let others = [median(pair[0])?, median(pair[1])?];
        let lowest = py::extreme(others.iter(), false)?;
        if !py::lt(&mine, &py::mul(&json!(0.8), lowest)?)? {
            return Ok(false);
        }
    }
    Ok(true)
}

/// `gate(c, candidate)`: every diagnostic of the candidate's ticket needs a locally verified
/// comparison of this candidate, in the current environment, with all its evidence readable.
pub fn gate(c: &Store, candidate: &Value) -> Result<Value, Error> {
    let mut summaries = Vec::new();
    for d in c.all("diagnostic")? {
        if !py::eq(at(&d, "ticket")?, at(candidate, "ticket")?) {
            continue;
        }
        let mut comparisons = Vec::new();
        for r in c.all("comparison")? {
            let spec = at(&r, "spec")?;
            if py::eq(at(at(spec, "diagnostic")?, "id")?, at(&d, "id")?)
                && in_values(at(candidate, "pins")?, at(at(spec, "refs")?, "candidate")?)?
            {
                comparisons.push(r);
            }
        }
        let message = py::str(at(&d, "id")?);
        let verified = comparisons
            .last()
            .map(|r| at(r, "state").map(|s| is(s, "verified_locally")))
            .transpose()?
            .unwrap_or(false);
        require(verified, "reproduction_required", &message)?;
        let r = comparisons.last().cloned().unwrap_or_default();
        let spec = at(&r, "spec")?;
        let ok = py::eq(
            &get(&r, "environment", Value::Null)?,
            &bundle_environment(c)?,
        ) && is(at(spec, "image")?, PYTHON)
            && py::eq(
                at(spec, "probe")?,
                &json!(sha256_hex(&engine_file(c, "economy_probe.py")?)),
            );
        require(ok, "environment_changed", "")?;
        let mut refs = py::iterate(at(&r, "evidence")?)?;
        refs.extend(values(at(spec, "source")?)?);
        refs.push(at(spec, "probe")?.clone());
        refs.push(at(spec, "peer")?.clone());
        for reference in &refs {
            read(c, reference)?;
        }
        summaries.push(json!({
            "bundle": at(&r, "id")?, "spec": dig(spec)?, "evidence": at(&r, "evidence")?,
        }));
    }
    Ok(Value::Array(summaries))
}

const TELEMETRY: [&str; 10] = [
    "release",
    "cohort",
    "at",
    "eligible",
    "queries",
    "completed",
    "declines",
    "reservation_errors",
    "baseline_p95",
    "minimum_size",
];

/// The `checkout` telemetry sample is well formed for this release and event.
fn telemetry_ok(release: &Value, event: &Value, sample: &Value) -> Result<bool, Error> {
    let Value::Object(fields) = sample else {
        return Ok(false);
    };
    if !(fields.len() == TELEMETRY.len() && TELEMETRY.iter().all(|k| fields.contains_key(*k))) {
        return Ok(false);
    }
    if !py::eq(&fields["release"], at(release, "id")?)
        || !py::eq(&fields["cohort"], at(release, "exposure")?)
    {
        return Ok(false);
    }
    let int = |k: &str| -> Option<i64> {
        match &fields[k] {
            Value::Number(n) if !n.is_f64() => {
                n.as_i64().filter(|i| (0..=(1 << 53) - 1).contains(i))
            }
            _ => None,
        }
    };
    if TELEMETRY[1..].iter().any(|k| int(k).is_none()) {
        return Ok(false);
    }
    let t = now();
    let created = at(release, "created")?;
    let recent = json!(t - 300);
    let floor = py::extreme([created, &recent], true)?;
    if !(py::le(floor, &fields["at"])? && py::le(&fields["at"], &json!(t))?) {
        return Ok(false);
    }
    if !py::le(&fields["eligible"], &get(event, "samples", json!(0))?)? {
        return Ok(false);
    }
    let v = |k: &str| int(k).unwrap_or_default();
    Ok(
        v("completed") + v("declines") + v("reservation_errors") <= v("eligible")
            && v("baseline_p95") > 0,
    )
}

/// `observe(c, release, event)`: require eligible checkout traffic for a production conclusion,
/// independently of local proof. Returns `True`, `False` or `"regression"`.
pub fn observe(c: &mut Store, release: &Value, event: &Value) -> Result<Value, Error> {
    let links = get(at(release, "manifest")?, "reproductions", json!([]))?;
    if !py::truthy(&links) {
        return Ok(json!(true));
    }
    let sample = get(event, "checkout", Value::Null)?;
    if !sample.is_null() {
        require(
            telemetry_ok(release, event, &sample)?,
            "invalid_telemetry",
            "",
        )?;
    }
    let mut confirmed = true;
    let mut regression = false;
    for link in py::iterate(&links)? {
        let comp = c.need_value("comparison", at(&link, "bundle")?)?;
        let spec = at(&comp, "spec")?;
        let ok = py::eq(&json!(dig(spec)?), at(&link, "spec")?)
            && is(at(&comp, "state")?, "verified_locally")
            && in_values(
                at(at(release, "manifest")?, "pins")?,
                at(at(spec, "refs")?, "candidate")?,
            )?;
        require(ok, "stale_comparison", "")?;
        let mut state = "pending";
        if get(event, "healthy", Value::Null)? == json!(false)
            || py::truthy(&get(event, "duplicates", Value::Null)?)
            || py::truthy(&get(event, "errors", Value::Null)?)
        {
            state = "regression";
        } else if py::truthy(&sample)
            && py::le(
                at(at(spec, "diagnostic")?, "size")?,
                at(&sample, "minimum_size")?,
            )?
            && py::le(&json!(100), at(&sample, "eligible")?)?
        {
            let s = |k: &str| at(&sample, k).cloned();
            if py::truthy(&s("reservation_errors")?) || !py::eq(&s("queries")?, &s("eligible")?) {
                state = "regression";
            } else {
                let fast = py::truthy(&get(event, "healthy", Value::Null)?)
                    && match py::get_opt(event, "p95")? {
                        // `event.get("p95", float("inf"))`: no measurement is never fast.
                        None => false,
                        Some(p95) => py::lt(p95, &py::mul(&json!(0.8), &s("baseline_p95")?)?)?,
                    };
                let complete =
                    fast && py::eq(
                        &py::add(&s("completed")?, &s("declines")?)?,
                        &s("eligible")?,
                    ) && py::lt(&json!(0), &s("completed")?)?;
                state = if complete {
                    "confirmed"
                } else {
                    "investigate_latency_or_completion"
                };
            }
        }
        confirmed &= state == "confirmed";
        regression |= state == "regression";
        let release_id = at(release, "id")?;
        let event_id = at(event, "event")?;
        let comp_id = at(&comp, "id")?;
        let key = dig(&json!([comp_id, release_id, event_id]))?;
        let outcome = json!({
            "ticket": at(at(spec, "diagnostic")?, "ticket")?, "bundle": comp_id,
            "release": release_id, "observation": dig(&json!([release_id, event_id]))?,
            "state": state,
        });
        c.put(
            "replay_outcome",
            &key,
            outcome.as_object().expect("dict"),
            None,
        )?;
        let comp_key = comp_id
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "non-text comparison id"))?;
        let status = json!({"exposure": state, "followup": key});
        c.put(
            "replay_status",
            comp_key,
            status.as_object().expect("dict"),
            None,
        )?;
    }
    Ok(if regression {
        json!("regression")
    } else {
        json!(confirmed)
    })
}
