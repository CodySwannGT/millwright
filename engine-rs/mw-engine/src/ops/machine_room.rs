//! `engine/machine_room.py`: whether this machine has enough room for the factory's work, most
//! of the time.
//!
//! It does not ask whether the machine is shared: one with room to spare is fine, and one of its
//! own can be too small. Only time in which the factory worked here counts. What is kept is one
//! small record with a sum for each day.
//!
//! What the system shows (`waits`) is read when each engine looks, so two engines that look at
//! different moments keep different sums. The arithmetic on them is Python's: an `int` stays an
//! `int` where `min(1, x)` or `min(seconds, x)` picks the integer.

use super::{execution_firecracker, work};
use crate::py;
use mw_core::digest;
use mw_store::{Error, Store, now};
use serde_json::{Map, Value, json};
use std::path::Path;

const DAY: i64 = 86400;
const WEEK: i64 = 7;
/// Seconds between two looks. After more than that the machine slept or the factory stood still.
const GAP: i64 = 900;
/// Seconds of work that make a day count.
const WORKED: i64 = 900;
/// The part of its working time a day has to lose before it counts as short.
const LOST: f64 = 0.2;
/// Days that an answer needs: as many bad ones make it `short`, as many with room make it `ready`.
const ENOUGH: usize = 3;
const WHAT: [&str; 3] = ["processor", "memory", "disk"];
/// As in renew_service.py.
const ENDED: [&str; 3] = ["renewed", "went_back", "stopped"];
const RENEWAL: [&str; 6] = [
    "waiting",
    "renewing",
    "returning",
    "renewed",
    "went_back",
    "stopped",
];

fn get<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    Ok(py::get_opt(v, key)?.unwrap_or(&Value::Null))
}

fn float(v: f64) -> Value {
    serde_json::Number::from_f64(v).map_or(Value::Null, Value::Number)
}

/// `waits()`: seconds that work has waited since the system started, for each of the three. What
/// it does not show is missing.
fn waits() -> Map<String, Value> {
    let mut seen = Map::new();
    if !cfg!(target_os = "linux") {
        // A Mac counts no waiting, only how much wants to run. What is more than its processors can
        // take has to wait.
        let mut load = [0f64; 3];
        // SAFETY: getloadavg writes at most 3 doubles into the array it is given.
        #[allow(unsafe_code)]
        let n = unsafe { libc::getloadavg(load.as_mut_ptr(), 3) };
        let load = if n > 0 { load[0] } else { 0.0 };
        let share = if load != 0.0 {
            (1.0 - work::cpu_count() as f64 / load).max(0.0)
        } else {
            0.0
        };
        // `max(0, x)` keeps the int 0 when x is not above it; `... else 0` is an int too.
        let value = if load != 0.0 && share > 0.0 {
            float(share)
        } else {
            json!(0)
        };
        seen.insert("share".into(), value);
        return seen;
    }
    // Python sets `seen` only once both sums are read, then adds `host` if it can.
    let sums = || -> Option<(f64, f64)> {
        let text = std::fs::read_to_string("/proc/schedstat").ok()?;
        let rows: Vec<Vec<&str>> = text
            .lines()
            .filter(|l| l.starts_with("cpu"))
            .map(|l| l.split_whitespace().collect())
            .collect();
        let mut ran: i128 = 0;
        for row in &rows {
            ran += row.get(7)?.parse::<i128>().ok()?;
        }
        let ran = ran as f64 / 1e9;
        if ran == 0.0 {
            return Some((0.0, 0.0));
        }
        let mut waited: i128 = 0;
        for row in &rows {
            waited += row.get(8)?.parse::<i128>().ok()?;
        }
        Some((ran, waited as f64 / 1e9))
    };
    if let Some((ran, waited)) = sums()
        && ran != 0.0
    {
        seen.insert("ran".into(), float(ran));
        seen.insert("processor".into(), float(waited));
        // In a virtual machine: what ran for these processors while their host gave the time to
        // somebody else.
        let steal = std::fs::read_to_string("/proc/stat")
            .ok()
            .and_then(|s| s.split_whitespace().nth(8).map(str::to_string))
            .and_then(|v| v.parse::<i64>().ok());
        // SAFETY: sysconf has no preconditions.
        #[allow(unsafe_code)]
        let tick = unsafe { libc::sysconf(libc::_SC_CLK_TCK) };
        if let Some(steal) = steal
            && tick > 0
        {
            seen.insert("host".into(), float(steal as f64 / tick as f64));
        }
    }
    for (what, name) in [("memory", "memory"), ("disk", "io")] {
        // `full` is the time in which nothing at all could go on. With other work on the machine
        // it rather says too little.
        let full = std::fs::read_to_string(Path::new("/proc/pressure").join(name))
            .ok()
            .and_then(|text| {
                let line = text.lines().find(|x| x.starts_with("full "))?.to_string();
                let tail = line.rsplit_once("total=").map_or(line.as_str(), |(_, t)| t);
                tail.trim().parse::<i64>().ok()
            });
        if let Some(total) = full {
            seen.insert(what.into(), float(total as f64 / 1e6));
        }
    }
    seen
}

/// `min(a, b)` for numbers: the first of the smallest, so an int stays an int.
fn least(a: &Value, b: &Value) -> Result<Value, Error> {
    Ok(if py::lt(b, a)? { b.clone() } else { a.clone() })
}

/// `lost(then, seen, seconds)`: seconds lost between two looks. None when the counters began
/// anew, because the system did.
fn lost(then: &Value, seen: &Value, seconds: i64) -> Result<Option<Map<String, Value>>, Error> {
    let (Value::Object(a), Value::Object(b)) = (then, seen) else {
        return Err(Error::raised("AttributeError"));
    };
    let s = json!(seconds);
    let mut found = Map::new();
    if a.contains_key("share") && b.contains_key("share") {
        let sum = py::add(&a["share"], &b["share"])?;
        found.insert(
            "processor".into(),
            py::truediv(&py::mul(&s, &sum)?, &json!(2))?,
        );
    }
    let mut more = Map::new();
    for k in a.keys() {
        if k != "share" && b.contains_key(k) {
            more.insert(k.clone(), py::sub(&b[k], &a[k])?);
        }
    }
    for v in more.values() {
        if py::lt(v, &json!(0))? {
            return Ok(None);
        }
    }
    if let Some(processor) = more.get("processor") {
        // It counts as time that ran, but nothing was done in it.
        let taken = more.get("host").cloned().unwrap_or(json!(0));
        let wanted = py::add(processor, py::item(&Value::Object(more.clone()), "ran")?)?;
        if py::truthy(&wanted) {
            let part = least(
                &json!(1),
                &py::truediv(&py::add(processor, &taken)?, &wanted)?,
            )?;
            found.insert("processor".into(), py::mul(&s, &part)?);
            let part = least(&json!(1), &py::truediv(&taken, &wanted)?)?;
            found.insert("host".into(), py::mul(&s, &part)?);
        } else {
            found.insert("processor".into(), json!(0));
            found.insert("host".into(), json!(0));
        }
    }
    for what in ["memory", "disk"] {
        if let Some(v) = more.get(what) {
            found.insert(what.into(), least(&s, v)?);
        }
    }
    Ok(Some(found))
}

/// `round(x, 1)`: an int stays an int.
fn round1(v: &Value) -> Result<Value, Error> {
    match v {
        Value::Number(n) if n.is_f64() => Ok(float(py::round(n.as_f64().unwrap_or(0.0), 1))),
        Value::Number(_) => Ok(v.clone()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `look(c, at)`: called every few minutes. Writes nothing while the factory does not work here.
pub fn look(c: &mut Store, at: i64) -> Result<(), Error> {
    let node = execution_firecracker::uname().1;
    let on = digest(&json!([node, work::cpu_count()])).map_err(|_| Error::raised("ValueError"))?;
    let kept = c.get("telemetry", "machine")?.unwrap_or_else(|| json!({}));
    let empty = json!({});
    let then = py::get(&kept, "last", &empty)?.clone();
    let working = work::busy_here(c, at)?;
    if !working && !py::truthy(get(&then, "working")?) {
        return Ok(());
    }
    // What was measured on another machine, or on this one before it got more processors, says
    // nothing about this one.
    let same = py::eq(get(&kept, "on")?, &json!(on));
    let mut days = Map::new();
    let Value::Object(stored) = py::get(&kept, "days", &empty)? else {
        return Err(Error::raised("AttributeError"));
    };
    for (k, v) in stored {
        let day: i64 = k.trim().parse().map_err(|_| Error::raised("ValueError"))?;
        let age = py::floordiv(at, DAY) - day;
        if same && (0..WEEK).contains(&age) {
            days.insert(k.clone(), v.clone());
        }
    }
    let seen = Value::Object(waits());
    let seconds = at
        - py::get(&then, "at", &json!(at))?
            .as_i64()
            .ok_or_else(|| Error::raised("TypeError"))?;
    if working
        && py::truthy(get(&then, "working")?)
        && py::eq(py::item(&kept, "on")?, &json!(on))
        && 0 < seconds
        && seconds <= GAP
        && let Some(more) = lost(py::item(&then, "seen")?, &seen, seconds)?
    {
        let key = py::floordiv(at, DAY).to_string();
        let day = days
            .get(&key)
            .cloned()
            .unwrap_or_else(|| json!({"worked": 0}));
        let mut record = day
            .as_object()
            .cloned()
            .ok_or_else(|| Error::raised("TypeError"))?;
        record.insert(
            "worked".into(),
            py::add(py::item(&day, "worked")?, &json!(seconds))?,
        );
        for (what, s) in &more {
            let sum = py::add(py::get(&day, what, &json!(0))?, s)?;
            record.insert(what.clone(), round1(&sum)?);
        }
        days.insert(key, Value::Object(record));
    }
    let mut row = Map::new();
    row.insert("on".into(), json!(on));
    row.insert(
        "last".into(),
        json!({"at": at, "working": working, "seen": seen}),
    );
    row.insert("days".into(), Value::Object(days));
    c.put("telemetry", "machine", &row, None)?;
    Ok(())
}

/// `report(c)`: one answer for the whole factory. It blocks nothing, and it is no alert: those
/// hold up updates.
/// `label(home)`: what provision.py calls the service of this factory. macOS tells it only to the
/// first process of a service, and this never runs there. None where Python's `str.encode` would
/// refuse the path (a name that is not UTF-8), which both of its callers take for no answer.
pub fn label(home: &Path) -> Option<String> {
    let resolved = std::fs::canonicalize(home).unwrap_or_else(|_| home.to_path_buf());
    let text = resolved.to_str()?;
    Some(format!(
        "org.millwright.{}",
        &mw_core::sha256_hex(text.as_bytes())[..16]
    ))
}

/// `service(home)`: how macOS runs the service of this factory, and with it everything the
/// factory does here: `limited` or `free`. `unknown` if it does not say so. None on another
/// system.
fn service(home: &Path) -> Option<&'static str> {
    if !cfg!(target_os = "macos") {
        return None;
    }
    Some(spawned(home, launchctl))
}

/// What `launchctl print` says about the service, through `run`: its exit status and output, or
/// None when it could not run or did not end within 5 seconds.
fn spawned(home: &Path, run: impl Fn(&[String]) -> Option<(i32, String)>) -> &'static str {
    let Some(name) = label(home) else {
        return "unknown";
    };
    #[allow(unsafe_code)]
    // SAFETY: getuid has no preconditions and cannot fail.
    let uid = unsafe { libc::getuid() };
    let words = [
        "launchctl".to_string(),
        "print".to_string(),
        format!("gui/{uid}/{name}"),
    ];
    let Some((code, stdout)) = run(&words) else {
        return "unknown";
    };
    // `(?m)^\s*spawn type = (\w+)`: the first line that says it. Spaces before it that span
    // lines end at the start of such a line as well.
    let kind = crate::pylib::re::Regex::new(r"\s*spawn type = (\w+)");
    let found = stdout
        .split('\n')
        .find_map(|line| kind.match_(line).map(|m| m.get(1) == "interactive"));
    match found {
        Some(free) if code == 0 => {
            if free {
                "free"
            } else {
                "limited"
            }
        }
        _ => "unknown",
    }
}

/// `subprocess.run(words, capture_output=True, text=True, timeout=5)`: None for what Python
/// raises (no such program, a timeout, output that is not UTF-8).
fn launchctl(words: &[String]) -> Option<(i32, String)> {
    use std::io::Read;
    use std::process::{Command, Stdio};
    use std::time::{Duration, Instant};
    let mut child = Command::new(&words[0])
        .args(&words[1..])
        .stdin(Stdio::inherit())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .ok()?;
    let mut out = child.stdout.take()?;
    let mut err = child.stderr.take()?;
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
    let deadline = Instant::now() + Duration::from_secs(5);
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(10)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                break None;
            }
        }
    };
    let stdout = reader.join().unwrap_or_default();
    let stderr = drain.join().unwrap_or_default();
    let status = status?;
    std::str::from_utf8(&stderr).ok()?;
    let stdout = String::from_utf8(stdout).ok()?;
    use std::os::unix::process::ExitStatusExt;
    let code = status
        .code()
        .unwrap_or_else(|| -status.signal().unwrap_or(1));
    // Text mode reads every line end as a newline.
    Some((code, stdout.replace("\r\n", "\n").replace('\r', "\n")))
}

/// `renewal(home)`: what renew_service.py last wrote about replacing the definition of this
/// service. None if it never did. `root` is the installed package (Python's `ROOT`).
fn renewal(home: &Path, root: &Path) -> Result<Option<Value>, Error> {
    use std::io::Read;
    let root = std::fs::canonicalize(root).unwrap_or_else(|_| root.to_path_buf());
    let Some(parent) = root.parent() else {
        return Ok(None);
    };
    if parent.file_name().is_none_or(|n| n != "versions") {
        return Ok(None);
    }
    let Some(prefix) = parent.parent() else {
        return Ok(None);
    };
    let mut data = Vec::new();
    let read = std::fs::File::open(prefix.join("service-renewal/state.json"))
        .and_then(|f| f.take(65536).read_to_end(&mut data));
    if read.is_err() {
        return Ok(None);
    }
    let row = match py::json::loads(&data) {
        Ok(row) => row,
        Err(py::json::Loads::Invalid(_)) => return Ok(None),
        Err(py::json::Loads::Unrepresentable) => {
            return Err(Error::new(
                crate::FALLBACK,
                "a renewal state outside Rust's exact range",
            ));
        }
    };
    let Value::Object(m) = &row else {
        return Ok(None);
    };
    let whole = |k: &str| {
        m.get(k)
            .map(|v| matches!(v, Value::Number(n) if n.is_i64() || n.is_u64()))
    };
    let (Some(said), Some(state), Some(at), Some(since)) =
        (m.get("label"), m.get("state"), whole("at"), whole("since"))
    else {
        return Ok(None);
    };
    let mine = label(home).is_some_and(|l| said == &json!(l));
    let known = state.as_str().is_some_and(|s| RENEWAL.contains(&s));
    Ok((mine && known && at && since).then_some(row))
}

/// `renew(row)`: what helps against the limit of macOS, given what has been tried.
fn renew(row: Option<&Value>) -> Vec<&'static str> {
    if row.is_some_and(|r| ["waiting", "renewing"].contains(&r["state"].as_str().unwrap_or(""))) {
        return vec![
            "Nothing now: the service is renewed as soon as nothing runs here.",
            "If that takes too long, pause the factory with the reason maintenance. Then it happens when the running work has ended. Resume the factory when it says `renewed` here.",
        ];
    }
    vec![
        "Run millwright provision once with this machine's configuration, then look here again. The service is renewed as soon as nothing runs here. If the factory does not answer as usual afterwards, the old definition comes back.",
    ]
}

/// `about_service(c, runs, row)`: how macOS runs the service, and what came of a renewal. Whoever
/// paused the factory for that has to hear that it can go on.
fn about_service(c: &Store, runs: &str, row: Option<&Value>) -> Result<Value, Error> {
    let system = c.need("system", "instance")?;
    let state = row.map_or("", |r| r["state"].as_str().unwrap_or(""));
    let paused = ENDED.contains(&state)
        && py::truthy(py::item(&system, "paused")?)
        && py::eq(
            py::get(&system, "pause_reason", &Value::Null)?,
            &json!("maintenance"),
        );
    let mut out = Map::new();
    out.insert("runs".into(), json!(runs));
    if let Some(row) = row {
        let mut shown = Map::new();
        for k in ["state", "since", "at", "reason", "spawn", "cut_off"] {
            if let Some(v) = row.get(k) {
                shown.insert(k.into(), v.clone());
            }
        }
        out.insert("renewal".into(), Value::Object(shown));
    }
    if paused {
        out.insert(
            "next".into(),
            json!("The factory is still paused for maintenance. Resume it if that was for this."),
        );
    }
    Ok(Value::Object(out))
}

pub fn report(c: &Store) -> Result<Value, Error> {
    let today = py::floordiv(now(), DAY);
    let kept = c.get("telemetry", "machine")?.unwrap_or_else(|| json!({}));
    let empty = json!({});
    let Value::Object(stored) = py::get(&kept, "days", &empty)? else {
        return Err(Error::raised("AttributeError"));
    };
    let mut days = Vec::new();
    for (k, v) in stored {
        let day: i64 = k.trim().parse().map_err(|_| Error::raised("ValueError"))?;
        if (0..WEEK).contains(&(today - day)) && py::le(&json!(WORKED), py::item(v, "worked")?)? {
            days.push(v.clone());
        }
    }
    let (mut short, mut hidden, mut mixed) = (Vec::new(), Vec::new(), Vec::new());
    let (runs, row) = (service(&c.home), renewal(&c.home, &c.root)?);
    if runs == Some("limited") {
        short.push(json!({
            "what": "service",
            "say": "macOS gives this factory's service less processor time and disk than other programs. In a measurement the same tests took twice as long.",
            "options": renew(row.as_ref()),
        }));
    }
    for what in WHAT {
        let known: Vec<&Value> = days
            .iter()
            .filter(|v| v.as_object().is_some_and(|m| m.contains_key(what)))
            .collect();
        let mut bad: Vec<&Value> = Vec::new();
        for v in &known {
            let limit = py::mul(&json!(LOST), py::item(v, "worked")?)?;
            if py::le(&limit, py::item(v, what)?)? {
                bad.push(v);
            }
        }
        if bad.len() >= ENOUGH {
            let minutes = |key: &str| -> Result<i64, Error> {
                let mut total = json!(0);
                for v in &bad {
                    total = py::add(&total, py::get(v, key, &json!(0))?)?;
                }
                let per = py::truediv(&total, &json!(bad.len()))?;
                let per = py::truediv(&per, &json!(60))?;
                Ok(py::round_int(per.as_f64().unwrap_or(0.0)))
            };
            let host = if what == "processor" {
                minutes("host")?
            } else {
                0
            };
            let say = format!(
                "Work waited for the {what} on {} of {} days, about {} minutes a day.",
                bad.len(),
                known.len(),
                minutes(what)?
            );
            let mut row = Map::new();
            row.insert("what".into(), json!(what));
            row.insert("days".into(), json!(bad.len()));
            row.insert("of".into(), json!(known.len()));
            row.insert("minutes_a_day".into(), json!(minutes(what)?));
            if host != 0 {
                row.insert("taken_by_host".into(), json!(host));
            }
            let extra = if host != 0 {
                format!(" The host of this virtual machine took about {host} of them.")
            } else {
                String::new()
            };
            row.insert("say".into(), json!(say + &extra));
            row.insert("options".into(), json!(options(c, what, host)?));
            short.push(Value::Object(row));
        } else if days.len() >= ENOUGH && ENOUGH > known.len() - bad.len() {
            // Few days alone leave only this one open. A bad one among them is a sign, and then it
            // is not `ready`.
            if bad.is_empty() {
                hidden.push(what);
            } else {
                mixed.push(format!(
                    "Work waited for the {what} on {} of {} days.",
                    bad.len(),
                    known.len()
                ));
            }
        }
    }
    let told = days.len() >= ENOUGH
        && hidden.len() < WHAT.len()
        && (!short.is_empty() || mixed.is_empty());
    let state = if !short.is_empty() {
        "short"
    } else if told {
        "ready"
    } else {
        "unknown"
    };
    let mut out = Map::new();
    out.insert("state".into(), json!(state));
    out.insert("days".into(), json!(days.len()));
    if !short.is_empty() {
        out.insert("short".into(), json!(short));
    }
    // Never guessed. Whoever reads `ready` has to see what it does not cover.
    if !hidden.is_empty() {
        out.insert("not_shown".into(), json!(hidden));
    }
    if let Some(runs) = runs {
        out.insert("service".into(), about_service(c, runs, row.as_ref())?);
    }
    if !told {
        let next = if mixed.is_empty() {
            format!(
                "An answer needs {ENOUGH} days of a week on which the factory works on this machine."
            )
        } else {
            format!(
                "{} That is between the two: `ready` needs {ENOUGH} days with room, and `short` \
                 needs {ENOUGH} without.",
                mixed.join(" ")
            )
        };
        out.insert("next".into(), json!(next));
    }
    Ok(Value::Object(out))
}

/// `options(c, what, host=0)`: what can help, the cheapest first. Nobody has to do any of it.
fn options(c: &Store, what: &str, host: i64) -> Result<Vec<String>, Error> {
    let slots = py::item(&c.need("system", "instance")?, "slots")?.clone();
    let mut out = Vec::new();
    if host != 0 {
        out.push(
            "Ask for reserved processors where this virtual machine runs, or move it to another \
             host."
                .to_string(),
        );
    }
    if what == "disk" {
        out.push(
            "Keep temporary files in memory, if there is enough: start the service with TMPDIR on \
             a disk in memory."
                .to_string(),
        );
    }
    if py::lt(&json!(1), &slots)? {
        out.push(format!(
            "Work on fewer tickets at once. Now it may be {}.",
            py::str(&slots)
        ));
    }
    out.push("Let another approved machine take part of the work.".into());
    out.push(
        "If other programs run here: limit them, or give the factory priority over them.".into(),
    );
    out.push(format!(
        "Give the factory a machine of its own{}. Where it has to be shared, a virtual machine \
         with reserved processors and memory. That can cost money, so the owner decides. A \
         container does not help: its limit holds back the factory and not the others.",
        if what == "disk" {
            " with a faster disk"
        } else {
            ""
        }
    ));
    Ok(out)
}

/// `pointer(c)`: for the reports of one project. Whoever reads only those should not miss it.
/// `health` has all of it.
pub fn pointer(c: &Store) -> Result<Map<String, Value>, Error> {
    let found = report(c)?;
    let rows = py::iterate(py::get(&found, "short", &json!([]))?)?;
    let mut out = Map::new();
    if !rows.is_empty() {
        let say: Vec<Value> = rows.iter().map(|row| row["say"].clone()).collect();
        out.insert(
            "machine".into(),
            json!({"state": "short", "say": say,
                   "next": "This concerns the whole factory. health says what can help."}),
        );
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    //! The parts of test_machine_room.py's service tests that do not need a Mac: what
    //! `launchctl print` says, and what renew_service.py wrote.
    use super::*;

    fn said(kind: Option<&str>) -> Option<(i32, String)> {
        kind.map(|kind| {
            if kind.is_empty() {
                (113, String::new())
            } else {
                (
                    0,
                    format!("gui/501/x = {{\n\tstate = running\n\n\tspawn type = {kind}\n\tjetsam priority = 40\n}}\n"),
                )
            }
        })
    }

    #[test]
    fn what_macos_says_of_the_service() {
        let home = std::env::temp_dir();
        let name = format!(
            "org.millwright.{}",
            &mw_core::sha256_hex(
                std::fs::canonicalize(&home)
                    .unwrap()
                    .to_str()
                    .unwrap()
                    .as_bytes()
            )[..16]
        );
        assert_eq!(label(&home).unwrap(), name);
        for (kind, runs) in [
            (Some("daemon (3)"), "limited"),
            (Some("background (5)"), "limited"),
            (Some("adaptive (6)"), "limited"),
            (Some("interactive (4)"), "free"),
            (Some(""), "unknown"),
            (None, "unknown"),
        ] {
            let asked = std::cell::RefCell::new(Vec::new());
            let got = spawned(&home, |words| {
                asked.borrow_mut().push(words.to_vec());
                said(kind)
            });
            assert_eq!(got, runs, "{kind:?}");
            #[allow(unsafe_code)]
            // SAFETY: getuid has no preconditions and cannot fail.
            let uid = unsafe { libc::getuid() };
            assert_eq!(
                asked.into_inner(),
                [[
                    "launchctl".to_string(),
                    "print".into(),
                    format!("gui/{uid}/{name}")
                ]]
            );
        }
        // Not on a Mac: nobody is asked, and nothing is said about it.
        if !cfg!(target_os = "macos") {
            assert_eq!(service(&home), None);
        }
        let limited = renew(None);
        assert!(limited[0].contains("millwright provision once"));
    }

    #[test]
    fn what_came_of_the_renewal_is_told() {
        let (_home, mut c) = crate::ops::testkit::store(&json!([]), &json!([]), &json!([]), 4);
        let dir = work::TempDir::new().unwrap();
        let base = dir.0.canonicalize().unwrap();
        let place = base.join("site/versions/x");
        let folder = base.join("site/service-renewal");
        std::fs::create_dir_all(&place).unwrap();
        std::fs::create_dir_all(&folder).unwrap();
        let home = c.home.clone();
        let system = py::merge(
            &c.need("system", "instance").unwrap(),
            json!({"paused": false}),
        );
        c.lock().unwrap();
        c.put("system", "instance", system.as_object().unwrap(), None)
            .unwrap();
        let row = json!({"label": label(&home).unwrap(), "home": "/private", "since": 5, "at": 7,
                         "reason": "a ticket is being worked on"});
        // Outside an installation nothing is read.
        assert_eq!(renewal(&home, &base).unwrap(), None);
        let write = |v: &str| std::fs::write(folder.join("state.json"), v).unwrap();
        for (state, told) in [
            ("waiting", "Nothing now"),
            ("renewing", "Nothing now"),
            ("went_back", "provision once"),
            ("stopped", "provision once"),
        ] {
            write(&py::merge(&row, json!({"state": state})).to_string());
            let found = renewal(&home, &place).unwrap();
            assert_eq!(
                about_service(&c, "limited", found.as_ref()).unwrap(),
                json!({"runs": "limited", "renewal": {"state": state, "since": 5, "at": 7, "reason": row["reason"]}})
            );
            assert!(renew(found.as_ref())[0].contains(told), "{state}");
        }
        // Somebody paused the factory for it. That must not be forgotten.
        write(&py::merge(&row, json!({"state": "renewed", "spawn": "interactive"})).to_string());
        let found = renewal(&home, &place).unwrap();
        assert_eq!(
            about_service(&c, "limited", found.as_ref()).unwrap()["renewal"]["spawn"],
            "interactive"
        );
        for (paused, reason, said) in [
            (false, Value::Null, false),
            (true, json!("storage"), false),
            (true, json!("maintenance"), true),
        ] {
            let system = py::merge(
                &c.need("system", "instance").unwrap(),
                json!({"paused": paused, "pause_reason": reason}),
            );
            c.lock().unwrap();
            c.put("system", "instance", system.as_object().unwrap(), None)
                .unwrap();
            let got = about_service(&c, "limited", found.as_ref()).unwrap();
            assert_eq!(
                got.get("next")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .contains("still paused"),
                said
            );
        }
        write(&py::merge(&row, json!({"state": "waiting"})).to_string());
        let found = renewal(&home, &place).unwrap();
        assert!(
            about_service(&c, "limited", found.as_ref())
                .unwrap()
                .get("next")
                .is_none()
        );
        for broken in [
            String::new(),
            "[]".into(),
            "{}".into(),
            py::merge(&row, json!({"state": "other"})).to_string(),
            py::merge(&row, json!({"state": "waiting", "at": "x"})).to_string(),
            py::merge(&row, json!({"state": "waiting", "label": "x"})).to_string(),
            py::merge(&row, json!({"state": "waiting", "at": true})).to_string(),
        ] {
            write(&broken);
            let found = renewal(&home, &place).unwrap();
            assert_eq!(found, None, "{broken}");
            assert_eq!(
                about_service(&c, "limited", None).unwrap(),
                json!({"runs": "limited"})
            );
        }
    }
}
