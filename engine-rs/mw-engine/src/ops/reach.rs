//! `engine/reach.py`, in part: machines the factory reaches out to. Only closed sessions and closed
//! checks run there. What they mean is decided here.
//!
//! It decides where work may go (`out`, `free`, `waiting`, `checker`, `takes`), whether a result
//! from another machine still counts (`results`, `trusted`), and runs what goes there: a session
//! (`job`, `launch`, through `agents::launch`) or one command of a check (`check`), over `ssh`
//! to the machine's forced command `millwright-session`. `configure` asks a machine what it can
//! do; `settle` leaves one that failed alone for a while.

use super::worker_io;
use crate::py;
use mw_store::{Error, Store, now, require, safe, uid};
use serde_json::{Map, Value, json};
use std::path::Path;

const SSH: [&str; 9] = [
    "ssh",
    "-T",
    "-oBatchMode=yes",
    "-oStrictHostKeyChecking=yes",
    "-oClearAllForwardings=yes",
    "-oForwardAgent=no",
    "-oConnectTimeout=15",
    "-oServerAliveInterval=15",
    "-oServerAliveCountMax=4",
];
/// The machine takes no job right now, or the connection ended.
pub const GONE: [i32; 2] = [75, 255];
/// Failures of the machine and its login, not of the work.
const MACHINE: [&str; 3] = ["worker_lost", "quota", "reauthenticate"];

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(v, key)
}

fn get(v: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_default(v, key, &Value::Null)?.clone())
}

fn get_or(v: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_default(v, key, &default)?.clone())
}

/// `out(a)`: whether the session of this attempt runs elsewhere. Afterwards the work goes on here.
pub fn out(a: &Value) -> Result<bool, Error> {
    Ok(py::truthy(&get(a, "place")?) && !py::truthy(&get(a, "launched")?))
}

/// Whether the factory knows any machine at all. Without one, nothing goes elsewhere.
pub fn any(c: &Store) -> Result<bool, Error> {
    Ok(!c.all("reach")?.is_empty())
}

/// How many of `items` equal `x`, as `Counter` or a `dict.get(x, 0)` count.
fn count(items: &[Value], x: &Value) -> usize {
    items.iter().filter(|v| py::eq(v, x)).count()
}

/// `used[x] / slots`, then the ID: the emptiest first.
fn emptiest(rows: &mut [(Value, usize)], slots: &str) -> Result<(), Error> {
    let mut failed = None;
    rows.sort_by(|(a, ua), (b, ub)| {
        let key = |row: &Value, used: usize| -> Result<Value, Error> {
            py::truediv(&json!(used), at(row, slots)?)
        };
        let order = (|| -> Result<std::cmp::Ordering, Error> {
            let (ka, kb) = (key(a, *ua)?, key(b, *ub)?);
            if !py::eq(&ka, &kb) {
                return py::ordering(&ka, &kb);
            }
            py::ordering(at(a, "id")?, at(b, "id")?)
        })();
        order.unwrap_or_else(|e| {
            failed.get_or_insert(e);
            std::cmp::Ordering::Equal
        })
    });
    failed.map_or(Ok(()), Err)
}

/// `_open(c, active)`: machines with a free slot, the emptiest first.
fn open(c: &Store, active: &[Value]) -> Result<Vec<Value>, Error> {
    let mut places = Vec::new();
    for a in active {
        if out(a)? {
            let place = at(a, "place")?.clone();
            py::hashable(&place)?;
            places.push(place);
        }
    }
    let mut rows = Vec::new();
    for x in c.all("reach")? {
        if !py::truthy(at(&x, "enabled")?) {
            continue;
        }
        if py::lt(&json!(now()), &get_or(&x, "away", json!(0))?)? {
            continue;
        }
        let used = count(&places, at(&x, "id")?);
        if py::lt(&json!(used), at(&x, "slots")?)? {
            rows.push((x, used));
        }
    }
    emptiest(&mut rows, "slots")?;
    Ok(rows.into_iter().map(|(x, _)| x).collect())
}

/// `takes(c, place, profile)`: whether the login of that machine can do what this agent does here.
/// A paid key never leaves the factory.
pub fn takes(c: &Store, place: &Value, profile: &Value) -> Result<bool, Error> {
    let p = c.get_id("profile", profile)?.unwrap_or_else(py::dict);
    let when = json!(now());
    Ok(py::truthy(&get(&p, "enabled")?)
        && py::truthy(&get(&p, "authorized")?)
        && py::within(at(place, "providers")?, &get(&p, "provider")?)?
        && !py::truthy(&get(&p, "metered")?)
        && !py::truthy(&get(&p, "resume")?)
        && !py::truthy(&get(&p, "argv")?)
        && py::lt(&when, &get_or(&p, "expires", json!(0))?)?
        && py::le(&get_or(&p, "blocked_until", json!(0))?, &when)?)
}

/// `free(c, p, t, profiles, active)`: the machine that takes this ticket now. Only an owner says
/// whose code a machine may see: `policy.workers`.
pub fn free(
    c: &Store,
    p: &Value,
    t: &Value,
    profiles: &Value,
    active: &[Value],
) -> Result<Option<Value>, Error> {
    for x in open(c, active)? {
        if may(c, &x, p, t, profiles)? {
            return Ok(Some(x));
        }
    }
    Ok(None)
}

/// `_may(c, place, p, t, profiles)`.
fn may(c: &Store, place: &Value, p: &Value, t: &Value, profiles: &Value) -> Result<bool, Error> {
    if !py::eq(at(t, "role")?, &json!("implementation")) {
        return Ok(false);
    }
    let allowed = get_or(at(p, "policy")?, "workers", json!([]))?;
    if !py::within(&allowed, at(place, "id")?)? {
        return Ok(false);
    }
    for name in py::iterate(profiles)? {
        if takes(c, place, &name)? {
            return Ok(true);
        }
    }
    Ok(false)
}

/// `again(c, p, t, profiles)`: when the first pause ends of a machine that could take this
/// ticket. None when there is no such pause.
pub fn again(c: &Store, p: &Value, t: &Value, profiles: &Value) -> Result<Option<Value>, Error> {
    let mut first: Option<Value> = None;
    for x in c.all("reach")? {
        if !py::truthy(at(&x, "enabled")?)
            || !py::lt(&json!(now()), &get_or(&x, "away", json!(0))?)?
            || !may(c, &x, p, t, profiles)?
        {
            continue;
        }
        let away = at(&x, "away")?.clone();
        first = match first {
            Some(f) if !py::lt(&away, &f)? => Some(f),
            _ => Some(away),
        };
    }
    Ok(first)
}

/// `waiting(c, active)`: whether any machine could take something now.
pub fn waiting(c: &Store, active: &[Value]) -> Result<bool, Error> {
    Ok(!open(c, active)?.is_empty())
}

/// `checker(c, p, t, running)`: the machine that checks this ticket when there is no room here.
/// Checking is a permission of its own.
pub fn checker(c: &Store, p: &Value, t: &Value, running: &[Value]) -> Result<Value, Error> {
    let policy = at(p, "policy")?;
    // A browser, a prepared environment and a named provider need more than one command and one
    // answer.
    if py::truthy(&get(policy, "product")?)
        || py::truthy(at(&super::delivery_readiness::contract(policy)?, "active")?)
        || py::within(policy, &json!("execution"))?
        || py::within(t, &json!("execution"))?
        || py::truthy(at(&super::execution::config(c)?, "rev")?)
    {
        return Ok(Value::Null);
    }
    let mut places = Vec::new();
    for x in running {
        let place = get(x, "place")?;
        py::hashable(&place)?;
        places.push(place);
    }
    let workers = get_or(policy, "workers", json!([]))?;
    let when = json!(now());
    let mut rows = Vec::new();
    for x in c.all("reach")? {
        if !py::truthy(at(&x, "enabled")?) || !py::within(&workers, at(&x, "id")?)? {
            continue;
        }
        let resting = get_or(&x, "resting", json!({}))?;
        let mine = py::value::dict_get(&resting, at(p, "id")?)?
            .cloned()
            .unwrap_or_else(|| json!({}));
        if py::lt(&when, &get_or(&mine, "away", json!(0))?)? {
            continue;
        }
        let used = count(&places, at(&x, "id")?);
        if py::lt(&json!(used), &get_or(&x, "checks", json!(0))?)? {
            rows.push((x, used));
        }
    }
    emptiest(&mut rows, "checks")?;
    Ok(match rows.into_iter().next() {
        Some((x, _)) => at(&x, "id")?.clone(),
        None => Value::Null,
    })
}

/// `results(run)`: every result of a check, also of the steps in between when a change touches
/// several repositories.
pub fn results(run: &Value) -> Result<Vec<Value>, Error> {
    let mut out = py::iterate(&get_or(run, "tests", json!([]))?)?;
    for step in py::iterate(&get_or(run, "intermediate", json!([]))?)? {
        out.extend(py::iterate(at(&step, "checks")?)?);
    }
    Ok(out)
}

/// `trusted(c, tests)`: whether these results still count. Those of another machine do only while
/// it may check, without a break since then.
pub fn trusted(c: &Store, tests: &[Value]) -> Result<bool, Error> {
    let mut rows = Vec::new();
    for x in tests {
        if py::truthy(&get(x, "place")?) {
            let row = c.get_id("reach", at(x, "place")?)?.unwrap_or_else(py::dict);
            rows.push((x, row));
        }
    }
    for (x, row) in rows {
        let ok = py::truthy(&get(&row, "enabled")?)
            && py::truthy(&get(&row, "checks")?)
            && py::eq(at(&row, "grant")?, at(x, "grant")?);
        if !ok {
            return Ok(false);
        }
    }
    Ok(true)
}

/// `int(x)` for the numbers a budget holds: whole numbers stay, others are cut toward zero.
fn int(v: &Value) -> Result<Value, Error> {
    match v {
        Value::Bool(b) => Ok(json!(i64::from(*b))),
        Value::Number(n) if !n.is_f64() => Ok(v.clone()),
        Value::Number(n) => {
            let f = n.as_f64().unwrap_or(f64::NAN);
            if f.is_nan() {
                return Err(Error::raised("ValueError"));
            }
            let t = f.trunc();
            if !t.is_finite() || t.abs() >= 9.2e18 {
                // Python's int holds it; Rust's number cannot.
                return Err(Error::new(mw_store::FALLBACK, "a budget beyond 64 bits"));
            }
            Ok(json!(t as i64))
        }
        // `int(str)` and friends are not in a budget the engine writes.
        _ => Err(Error::raised("TypeError")),
    }
}

/// `time.time()`.
fn wall() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
}

#[cfg(test)]
thread_local! {
    /// A PATH in place of this process's, so that a test reaches a stand-in `ssh`.
    static TEST_PATH: std::cell::RefCell<Option<String>> = const { std::cell::RefCell::new(None) };
}

/// `_environment()`: what `ssh` needs of this process's environment, and nothing else.
fn environment() -> Vec<(String, String)> {
    #[allow(unused_mut)]
    let mut env: Vec<(String, String)> = ["PATH", "HOME", "SSH_AUTH_SOCK"]
        .iter()
        .filter_map(|k| std::env::var(k).ok().map(|v| ((*k).to_string(), v)))
        .collect();
    #[cfg(test)]
    if let Some(path) = TEST_PATH.with(|p| p.borrow().clone()) {
        for (k, v) in &mut env {
            if k == "PATH" {
                *v = path.clone();
            }
        }
    }
    env
}

/// `_command(row)`: the forced command of this key decides what really runs.
fn command(row: &Value) -> Result<Vec<Value>, Error> {
    let mut cmd: Vec<Value> = SSH.iter().map(|a| json!(a)).collect();
    cmd.push(at(row, "host")?.clone());
    cmd.push(json!("millwright-session"));
    Ok(cmd)
}

/// The command that reaches a machine and its environment.
pub type Connection = (Vec<Value>, Vec<(String, String)>);

/// `connection(c, place)`: the command and environment that reach the machine.
pub fn connection(c: &Store, place: &Value) -> Result<Connection, Error> {
    Ok((command(&c.need_value("reach", place)?)?, environment()))
}

/// `Popen(cmd)` refuses an argument that is not text, as `subprocess` does.
fn argv(cmd: &[Value]) -> Result<Vec<String>, Error> {
    cmd.iter()
        .map(|a| match a {
            Value::String(s) => Ok(s.clone()),
            other => {
                let mut e = Error::raised("TypeError");
                e.message = format!(
                    "expected str, bytes or os.PathLike object, not {}",
                    py_type(other)
                );
                Err(e)
            }
        })
        .collect()
}

fn py_type(v: &Value) -> &'static str {
    match v {
        Value::Null => "NoneType",
        Value::Bool(_) => "bool",
        Value::Number(n) if n.is_f64() => "float",
        Value::Number(_) => "int",
        Value::String(_) => "str",
        Value::Array(_) => "list",
        Value::Object(_) => "dict",
    }
}

/// `answer[key]` with the text Python's exception carries.
fn field<'a>(answer: &'a Value, key: &str) -> Result<&'a Value, Error> {
    let fail = |name: &str, message: String| {
        let mut e = Error::raised(name);
        e.message = message;
        e
    };
    match answer {
        Value::Object(m) => m
            .get(key)
            .ok_or_else(|| fail("KeyError", py::repr(&json!(key)))),
        Value::Array(_) => Err(fail(
            "TypeError",
            "list indices must be integers or slices, not str".into(),
        )),
        Value::String(_) => Err(fail(
            "TypeError",
            "string indices must be integers, not 'str'".into(),
        )),
        other => Err(fail(
            "TypeError",
            format!("'{}' object is not subscriptable", py_type(other)),
        )),
    }
}

/// `json.loads(line)` with the text of the exception Python raises.
fn answer_of(line: &[u8]) -> Result<Value, Error> {
    match py::json::loads(line) {
        Ok(v) => Ok(v),
        Err(py::json::Loads::Invalid("UnicodeDecodeError")) => Err(py::decode(line)
            .err()
            .unwrap_or_else(|| Error::raised("UnicodeDecodeError"))),
        Err(py::json::Loads::Invalid(_)) => {
            let text = String::from_utf8_lossy(line.strip_prefix(b"\xef\xbb\xbf").unwrap_or(line));
            let mut e = Error::raised("JSONDecodeError");
            e.message = py::json::error_message(&text).unwrap_or_default();
            Err(e)
        }
        // Python reads a value here that Rust does not hold exactly.
        Err(py::json::Loads::Unrepresentable) => Err(Error::new(
            mw_store::FALLBACK,
            "an answer from another machine that Rust cannot read",
        )),
    }
}

/// What `check` asks of the machine besides the command: `launch`'s limits of the container.
pub struct There<'a> {
    pub image: &'a str,
    pub command: &'a [String],
    pub memory: i64,
    pub scratch: i64,
    pub executable: bool,
    pub swap: bool,
    pub seconds: Value,
}

/// `check(c, place, artifact, ...)`: run one command of a check there. Any doubt about the
/// machine or its answer is no result at all.
pub fn check(
    c: &Store,
    place: &Value,
    artifact: &Path,
    there: &There,
) -> Result<(i64, bool, Vec<u8>), Error> {
    let source = std::fs::read(artifact).map_err(|e| py::os_error(&e))?;
    let sum = mw_core::sha256_hex(&source);
    let mut head = Map::new();
    head.insert("memory".into(), json!(there.memory));
    head.insert("scratch".into(), json!(there.scratch));
    head.insert("executable".into(), json!(there.executable));
    head.insert("swap".into(), json!(there.swap));
    head.insert("version".into(), json!(1));
    head.insert("op".into(), json!("check"));
    head.insert("image".into(), json!(there.image));
    head.insert("command".into(), json!(there.command));
    head.insert("seconds".into(), there.seconds.clone());
    head.insert("source".into(), json!(source.len()));
    head.insert("artifact".into(), json!(sum));
    let (cmd, env) = connection(c, place)?;
    // For the connection, the source and the start of the container.
    let limit = py::add(&there.seconds, &json!(60))?;
    let mut payload = py::dumps(&Value::Object(head), &py::Dumps::default()).into_bytes();
    payload.push(b'\n');
    payload.extend_from_slice(&source);
    let outcome = (|| -> Result<(i64, bool, Vec<u8>), Error> {
        let args = argv(&cmd)?;
        let seconds = py::Num::of(&limit)?.float();
        let budget = json!({"expires": wall() + seconds, "remaining_seconds": limit});
        let (raw, _) = worker_io::exchange(
            &args,
            None,
            &env,
            &c.home,
            &payload,
            &budget,
            96 << 20,
            true,
        )?;
        let (line, output) = match raw.iter().position(|b| *b == b'\n') {
            Some(i) => (&raw[..i], &raw[i + 1..]),
            None => (&raw[..], &raw[raw.len()..]),
        };
        let answer = answer_of(line)?;
        let good = py::eq(field(&answer, "version")?, &json!(1))
            && py::eq(field(&answer, "artifact")?, &json!(sum))
            && py::eq(field(&answer, "size")?, &json!(output.len()))
            && field(&answer, "rc")?.is_i64()
            && (0..=255).contains(&field(&answer, "rc")?.as_i64().unwrap_or(-1))
            && field(&answer, "timeout")?.is_boolean();
        require(good, "worker_lost", "invalid answer")?;
        let rc = field(&answer, "rc")?.as_i64().unwrap_or_default();
        let late = field(&answer, "timeout")?.as_bool().unwrap_or_default();
        Ok((rc, late, output.to_vec()))
    })();
    outcome.map_err(|e| {
        let caught = py::is_error(&e)
            || ["OSError", "ValueError", "KeyError", "TypeError"]
                .iter()
                .any(|cls| py::raised(&e, cls));
        if !caught {
            return e;
        }
        Error::new("worker_lost", format!("{}: {}", py::str(place), e.text()))
    })
}

/// `job(provider, command, budget, limit, source, payload)`: one line that describes the job,
/// then the source, then the task. That machine decides how the container runs.
pub fn job(
    provider: &Value,
    command: &[Value],
    budget: &Value,
    limit: &Value,
    source: &Path,
    payload: &[u8],
) -> Result<Vec<u8>, Error> {
    let seed = super::delivery_checks::tar_tree(source)?;
    let seconds = int(at(budget, "remaining_seconds")?)?;
    let mut head = Map::new();
    head.insert("version".into(), json!(1));
    head.insert("op".into(), json!("run"));
    head.insert("provider".into(), provider.clone());
    head.insert("command".into(), json!(command));
    head.insert("seconds".into(), seconds);
    head.insert("storage".into(), int(limit)?);
    head.insert("source".into(), json!(seed.len()));
    head.insert("task".into(), json!(payload.len()));
    let mut out = py::dumps(&Value::Object(head), &py::Dumps::default()).into_bytes();
    out.push(b'\n');
    out.extend(seed);
    out.extend_from_slice(payload);
    Ok(out)
}

/// `launch(c, t, workspace, slot)`: run the session where the attempt was placed. A machine that
/// fails is left alone for a while.
pub fn launch(c: &mut Store, t: &Value, workspace: &Value, slot: &Value) -> Result<(), Error> {
    let place = get(slot, "place")?;
    if !py::truthy(&place) {
        return super::agents::launch(c, t, workspace, slot, None, None);
    }
    match super::agents::launch(c, t, workspace, slot, None, None) {
        Err(e) if py::is_error(&e) => {
            if !MACHINE.contains(&e.code.as_str()) {
                return Err(e);
            }
            c.lock()?;
            settle(c, &place, Some(&e.code), e.text(), None)?;
            c.checkpoint()?;
            Err(Error::new(
                "worker_lost",
                format!("{}: {}", py::str(&place), e.code),
            ))
        }
        Err(e) => Err(e),
        Ok(()) => settle(c, &place, None, "", None),
    }
}

/// `settle(c, place, reason, detail, project)`: leave a machine that failed alone for a while,
/// longer each time. One that worked starts anew. With `project` only its checks rest there:
/// they need an image of their own, and no login.
pub fn settle(
    c: &mut Store,
    place: &Value,
    reason: Option<&str>,
    detail: &str,
    project: Option<&Value>,
) -> Result<(), Error> {
    let row = c.need_value("reach", place)?;
    let resting = get_or(&row, "resting", json!({}))?;
    let last = match project {
        Some(p) => {
            py::hashable(p)?;
            let key = py::str(p);
            get_or(&resting, &key, json!({}))?
        }
        None => row.clone(),
    };
    let news = if let Some(reason) = reason {
        let times = py::add(&get_or(&last, "failed", json!(0))?, &json!(1))?;
        let shift = py::Num::of(&times)?.float().min(7.0) as u32;
        let away = now() + (30i64 << shift).min(3600);
        json!({"failed": times, "away": away, "reason": reason,
               "detail": detail.chars().take(300).collect::<String>()})
    } else if py::truthy(&get(&last, "failed")?) {
        json!({"failed": 0, "away": 0, "reason": null, "detail": null})
    } else {
        return Ok(());
    };
    let updated = match project {
        Some(p) => {
            let mut rest = resting.as_object().cloned().unwrap_or_default();
            rest.insert(py::str(p), news);
            py::merge(&row, json!({"resting": rest}))
        }
        None => py::merge(&row, news),
    };
    let Value::Object(data) = updated else {
        return Err(Error::raised("TypeError"));
    };
    c.put("reach", &py::str(place), &data, None)?;
    Ok(())
}

/// `configure(c, a)`: add a machine, change it or stop using it. Asks the machine what it can do.
pub fn configure(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let id = match at(a, "id")? {
        Value::String(s) => s.clone(),
        _ => return Err(Error::new("invalid_id", "")),
    };
    safe(&id)?;
    require(id != "local" && id != "owner", "RESERVED_ID", "")?;
    let keys_ok = a.as_object().is_some_and(|m| {
        m.keys().all(|k| {
            matches!(
                k.as_str(),
                "id" | "host" | "slots" | "checks" | "enabled" | "expected"
            )
        })
    });
    require(keys_ok, "protected", "")?;
    let old = c.get("reach", &id)?.unwrap_or_else(|| json!({}));
    let expected = |fallback: Value| -> Result<Option<i64>, Error> {
        let v = get_or(a, "expected", fallback)?;
        Ok(Some(v.as_i64().ok_or_else(|| Error::raised("TypeError"))?))
    };
    if get(a, "enabled")? == json!(false) {
        require(py::truthy(&old), "missing", &id)?;
        let Value::Object(data) = py::merge(&old, json!({"enabled": false})) else {
            return Err(Error::raised("TypeError"));
        };
        let rev = expected(at(&old, "rev")?.clone())?;
        return c.put("reach", &id, &data, rev);
    }
    let host = get_or(a, "host", get(&old, "host")?)?;
    let host_ok = host.as_str().is_some_and(|h| {
        let mut chars = h.chars();
        chars.next().is_some_and(|c| c.is_ascii_alphanumeric())
            && chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '@' | '-'))
    });
    require(host_ok, "invalid_host", "")?;
    let host = host.as_str().unwrap_or_default().to_string();
    c.unlock()?;
    let asked = hello(&host);
    c.lock()?;
    let (can, why) = asked?;
    let can_ok = matches!(&can, Some(Value::Object(m)) if m.get("version").is_some_and(|v| py::eq(v, &json!(1))));
    require(can_ok, "worker_unreachable", &format!("{host}: {why}"))?;
    let can = can.unwrap_or_default();
    let providers = get(&can, "providers")?;
    let limit = get(&can, "slots")?;
    let most = get(&can, "checks")?;
    let int_in = |v: &Value, lo: i64, hi: i64| v.as_i64().is_some_and(|n| lo <= n && n <= hi);
    let providers_ok = match &providers {
        Value::Array(list) => {
            let mut ok = true;
            for x in list {
                py::hashable(x)?;
                ok &= x == "claude" || x == "codex";
            }
            ok
        }
        _ => false,
    };
    require(
        providers_ok && int_in(&limit, 1, 128) && int_in(&most, 0, 128),
        "invalid_worker_answer",
        "",
    )?;
    let limit_n = limit.as_i64().unwrap_or_default();
    let most_n = most.as_i64().unwrap_or_default();
    let slots = get_or(a, "slots", limit.clone())?;
    // Who checks decides what lands. So nobody gets that permission without being named for it.
    let kept = get_or(&old, "checks", json!(0))?;
    // `min(kept, most)` keeps the first of equals.
    let fallback = if py::lt(&most, &kept)? {
        most.clone()
    } else {
        kept
    };
    let checks = get_or(a, "checks", fallback)?;
    require(
        int_in(&slots, 1, limit_n) && int_in(&checks, 0, most_n),
        "capacity",
        "",
    )?;
    let mut names: Vec<String> = providers
        .as_array()
        .map(|l| {
            l.iter()
                .filter_map(|x| x.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    require(
        !names.is_empty() || py::truthy(&checks),
        "no_agent",
        &format!("{host} has no agent that is ready"),
    )?;
    names.sort();
    let lasts = py::truthy(&get(&old, "enabled")?)
        && py::truthy(&get(&old, "checks")?)
        && py::eq(at(&old, "host")?, &json!(host));
    let grant = if lasts {
        at(&old, "grant")?.clone()
    } else {
        json!(uid())
    };
    let short = |k: &str| -> Result<String, Error> {
        let v = get_or(&can, k, json!(""))?;
        Ok(py::str(&v).chars().take(40).collect())
    };
    let data = json!({
        "host": host, "slots": slots, "checks": checks, "grant": grant, "providers": names,
        "enabled": true, "failed": 0, "away": 0, "system": short("system")?, "machine": short("machine")?,
    });
    let Value::Object(data) = data else {
        return Err(Error::raised("TypeError"));
    };
    let rev = expected(get_or(&old, "rev", json!(0))?)?;
    c.put("reach", &id, &data, rev)
}

/// The machine's answer to hello, or why there is none (`subprocess.run(..., timeout=40)`).
fn hello(host: &str) -> Result<(Option<Value>, String), Error> {
    use std::io::Write;
    use std::process::{Command, Stdio};
    let cmd = argv(&command(&json!({"host": host}))?)?;
    let mut child = match Command::new(&cmd[0])
        .args(&cmd[1..])
        .env_clear()
        .envs(environment())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
    {
        Ok(child) => child,
        Err(e) => return Ok((None, oserror_name(&e).into())),
    };
    let mut stdin = child.stdin.take();
    let writer = std::thread::spawn(move || {
        if let Some(s) = stdin.as_mut() {
            let _ = s.write_all(b"{\"version\":1,\"op\":\"hello\"}\n");
        }
    });
    let (tx, rx) = std::sync::mpsc::channel();
    let pid = child.id();
    let waiter = std::thread::spawn(move || {
        let out = child.wait_with_output();
        let _ = tx.send(());
        out
    });
    if rx.recv_timeout(std::time::Duration::from_secs(40)).is_err() {
        // `subprocess.run` kills the child when the timeout passes.
        // SAFETY: kill on the child's own process ID.
        #[allow(unsafe_code)]
        unsafe {
            libc::kill(pid as libc::pid_t, libc::SIGKILL);
        }
        let _ = waiter.join();
        let _ = writer.join();
        return Ok((None, "TimeoutExpired".into()));
    }
    let _ = writer.join();
    let out = match waiter.join() {
        Ok(Ok(out)) => out,
        Ok(Err(e)) => return Ok((None, oserror_name(&e).into())),
        Err(_) => return Err(Error::raised("RuntimeError")),
    };
    // Whoever sets this up has to know what to repair.
    let text = String::from_utf8_lossy(&out.stderr);
    let trimmed = py::strip(&text);
    let chars: Vec<char> = trimmed.chars().collect();
    let why: String = chars[chars.len().saturating_sub(300)..].iter().collect();
    if out.status.code() != Some(0) {
        return Ok((None, why));
    }
    match py::json::loads(&out.stdout) {
        Ok(v) => Ok((Some(v), why)),
        Err(py::json::Loads::Invalid(kind)) => {
            let name = if kind == "UnicodeDecodeError" {
                "UnicodeDecodeError"
            } else {
                "JSONDecodeError"
            };
            Ok((None, if why.is_empty() { name.into() } else { why }))
        }
        Err(py::json::Loads::Unrepresentable) => Err(Error::new(
            mw_store::FALLBACK,
            "an answer from another machine that Rust cannot read",
        )),
    }
}

/// `type(e).__name__` of the OSError `subprocess` raises.
fn oserror_name(e: &std::io::Error) -> &'static str {
    py::os_error(e)
        .exception
        .as_deref()
        .map_or("OSError", |n| match n {
            "FileNotFoundError" => "FileNotFoundError",
            "PermissionError" => "PermissionError",
            _ => "OSError",
        })
}
