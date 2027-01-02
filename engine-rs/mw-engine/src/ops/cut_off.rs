//! `engine/cut_off.py`: work that was cut off goes on by itself, when nothing of it is left and
//! nothing of it went out.
//!
//! The machine starts again, a process is killed, or a laptop sleeps past the end of a run. That
//! is nobody's failure and needs nobody's decision. `recover` has settled the run by then: its
//! container is gone, its draft is saved, and a cost that nobody knows is counted with the most
//! it could be. Another machine that comes back later is turned away.
//!
//! The same holds when what the work must keep to was changed meanwhile: a rule, the project or
//! the agent. Claiming the ticket again asks everything anew, so what the change forbids does not
//! start.

use super::{faults, knowledge, readiness, work};
use crate::py::{self, at, truthy};
use mw_store::{Error, Store, driver_pid, monotonic_ns, now};
use serde_json::{Value, json};
use std::io::Write;
use std::path::PathBuf;
use std::sync::mpsc;
use std::time::Duration;

pub const CUT: [&str; 5] = [
    "launch_reconcile",
    "stale_attempt",
    "stale_intent",
    "stale_policy",
    "profile_changed",
];
/// Seconds between two signs of life.
pub const BEAT: i64 = 10;
/// A program that does not end by then no longer holds up its ticket. Its result is refused
/// anyway.
pub const HANGS: i64 = 3600;
/// An older version left such work lying. What is older may have been done by hand since.
pub const RECENT: i64 = 7 * 86400;
/// A ticket that is cut off again and again may be the reason for it.
pub const MOST: usize = 3;
pub const MEANING: [(&str, &str); 5] = [
    ("may_have_landed", "part of it may already be in place"),
    ("done_by_hand", "somebody was working on it step by step"),
    ("draft_not_saved", "its draft could not be saved"),
    (
        "long_ago",
        "that was more than a week ago, so somebody may have done it since",
    ),
    ("too_often", "it was cut off too often"),
];

/// `MEANING[cut]`.
pub fn meaning(cut: &str) -> &'static str {
    MEANING
        .iter()
        .find(|(k, _)| *k == cut)
        .map_or("", |(_, v)| *v)
}

fn get<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    Ok(py::get_opt(v, key)?.unwrap_or(&Value::Null))
}

/// `reason in CUT`: a tuple, so nothing is hashed.
fn cut(reason: &Value) -> Result<bool, Error> {
    Ok(CUT.iter().any(|k| reason == *k))
}

/// `c.get(kind, x or "", {})`.
fn record_or_empty(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    let id = if truthy(id) { id.clone() } else { json!("") };
    Ok(c.get_value(kind, &id)?.unwrap_or_else(|| json!({})))
}

/// `why(c, t)`: what speaks against going on by itself. None when nothing does, or when this is
/// no work that was cut off.
pub fn why(c: &Store, t: &Value) -> Result<Option<&'static str>, Error> {
    let last = record_or_empty(c, "attempt", get(t, "last_attempt")?)?;
    if at(t, "state")? != "suspended"
        || !cut(at(t, "cause")?)?
        || truthy(get(t, "attempt")?)
        || !py::eq(get(&last, "reason")?, at(t, "cause")?)
    {
        return Ok(None);
    }
    if truthy(get(t, "review_target")?)
        || truthy(get(t, "review_submission")?)
        || c.get_value("pr", &{
            let cand = get(t, "candidate")?;
            if truthy(cand) {
                cand.clone()
            } else {
                json!("")
            }
        })?
        .is_some_and(|pr| truthy(&pr))
    {
        // Its record comes before the first step. Without one nothing went out.
        return Ok(Some("may_have_landed"));
    }
    if at(&last, "worker")? == "local" && !truthy(get(&last, "automatic")?) {
        // Or it was waiting for somebody's review.
        return Ok(Some("done_by_hand"));
    }
    if c.get_value("workspace", at(&last, "id")?)?
        .is_some_and(|w| truthy(&w))
        && !py::eq(
            get(
                &record_or_empty(c, "checkpoint", get(t, "checkpoint")?)?,
                "attempt",
            )?,
            at(&last, "id")?,
        )
    {
        // Also when the draft of an earlier run is still there. It lacks what this one did.
        return Ok(Some("draft_not_saved"));
    }
    if py::lt(
        &json!(RECENT),
        &py::sub(&json!(now()), at(&last, "ended")?)?,
    )? {
        return Ok(Some("long_ago"));
    }
    // Somebody who changes the ticket has looked at it, so the count starts again.
    let version = py::get_opt(t, "version")?.cloned().unwrap_or(json!(0));
    let mut cuts = 0;
    for a in c.all("attempt")? {
        if py::eq(at(&a, "ticket")?, at(t, "id")?)
            && cut(get(&a, "reason")?)?
            && py::eq(at(&a, "version")?, &version)
        {
            cuts += 1;
        }
    }
    let most = py::get_opt(t, "max_attempts")?.cloned().unwrap_or(json!(4));
    Ok((cuts >= MOST || py::le(&most, &work::counted(t)?)?).then_some("too_often"))
}

fn pulse_path(c: &Store, id: &str) -> PathBuf {
    c.home.join("pulse").join(id)
}

/// `int((c.home / "pulse" / id).read_text())`, or None when it cannot be read.
fn last_beat(path: &PathBuf) -> Option<i64> {
    std::fs::read_to_string(path)
        .ok()
        .and_then(|text| crate::pylib::http_client::py_int(&text))
        .and_then(|n| i64::try_from(n).ok())
}

/// `_there(c, x)`: whether the program of this run still leaves its sign of life. Its number
/// alone says nothing: after a restart another program may have it.
fn there(c: &Store, x: &Value) -> Result<bool, Error> {
    let id = at(x, "id")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?;
    let Some(last) = last_beat(&pulse_path(c, id)) else {
        return Ok(false);
    };
    Ok((monotonic_ns() - last).abs() < 3 * BEAT * 1_000_000_000 && work::alive(at(x, "driver")?)?)
}

/// `ending(c, t)`: whether the run that was cut off has not noticed it yet, for example just after
/// the machine woke up. Its program may still check something or write into its folder.
pub fn ending(c: &Store, t: &Value) -> Result<bool, Error> {
    let last = record_or_empty(c, "attempt", get(t, "last_attempt")?)?;
    Ok(at(t, "state")? == "suspended"
        && cut(at(t, "cause")?)?
        && !truthy(get(t, "attempt")?)
        && py::lt(
            &json!(now()),
            &py::add(
                py::get_opt(&last, "ended")?.unwrap_or(&json!(0)),
                &json!(HANGS),
            )?,
        )?
        && there(c, &last)?)
}

fn beat(path: &PathBuf) {
    use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
    let write = || -> std::io::Result<()> {
        if let Some(dir) = path.parent() {
            match std::fs::DirBuilder::new().mode(0o700).create(dir) {
                Err(e) if e.kind() != std::io::ErrorKind::AlreadyExists => return Err(e),
                _ => {}
            }
        }
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(false) // As Python's os.open: each beat writes the same 20 digits.
            .mode(0o600)
            .open(path)?;
        f.write_all(format!("{:020}", monotonic_ns()).as_bytes())
    };
    // It only makes the count better. The work goes on without it.
    let _ = write();
}

/// `pulse(c, id)`: leave a sign of life while a process works on this. Without it nobody knows
/// later how long it worked. Dropping the guard ends it and takes the sign away.
pub struct Pulse {
    path: PathBuf,
    stop: Option<mpsc::Sender<()>>,
    thread: Option<std::thread::JoinHandle<()>>,
}

pub fn pulse(c: &Store, id: &str) -> Pulse {
    let path = pulse_path(c, id);
    let (stop, over) = mpsc::channel::<()>();
    let at = path.clone();
    let thread = std::thread::spawn(move || {
        loop {
            beat(&at);
            match over.recv_timeout(Duration::from_secs(BEAT as u64)) {
                Err(mpsc::RecvTimeoutError::Timeout) => continue,
                _ => return,
            }
        }
    });
    Pulse {
        path,
        stop: Some(stop),
        thread: Some(thread),
    }
}

impl Drop for Pulse {
    fn drop(&mut self) {
        drop(self.stop.take());
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
        let _ = std::fs::remove_file(&self.path);
    }
}

/// `idle(c, x, reason, at)`: nobody worked while the machine slept or was off. Count that as a
/// wait, so that it uses up no budget.
pub fn idle(c: &Store, x: Value, reason: &Value, when: &Value) -> Result<Value, Error> {
    let id = at(&x, "id")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?
        .to_string();
    let path = pulse_path(c, &id);
    let last = last_beat(&path);
    let mine = py::eq(get(&x, "driver")?, &json!(driver_pid()));
    let seen = there(c, &x)?;
    if mine || !seen {
        let _ = std::fs::remove_file(&path); // Otherwise `ending` still needs it.
    }
    let r = c.need("reservation", &id)?;
    let Some(started) = r.as_object().and_then(|m| m.get("started_ns")).cloned() else {
        return Ok(x);
    };
    if !cut(reason)? {
        return Ok(x);
    }
    // This clock stands still while the machine sleeps, and starts anew when the machine does.
    let clock = monotonic_ns();
    let mut until = at(&x, "reserved_until")?.clone();
    let there = mine || seen;
    if there || last.is_some() {
        let seen = match last {
            Some(l) if !there => clock.max(l + BEAT * 1_000_000_000),
            _ => clock,
        };
        let elapsed = py::sub(&json!(seen), &started)?;
        let worked = py::add(
            &py::add(
                at(&r, "at")?,
                &json!(py::floordiv(
                    elapsed.as_i64().ok_or_else(|| Error::raised("TypeError"))?,
                    1_000_000_000
                )),
            )?,
            &json!(1),
        )?;
        // Its container may have gone on without the process, but not past its end.
        if there || py::lt(&worked, &until)? {
            until = worked;
        }
    }
    let mut candidates = vec![until, at(&x, "started")?.clone()];
    for w in py::iterate(py::get_opt(&x, "waits")?.unwrap_or(&json!([])))? {
        let pair = py::iterate(&w)?;
        let [_, end] = <[Value; 2]>::try_from(pair).map_err(|_| Error::raised("ValueError"))?;
        candidates.push(end);
    }
    let mut until = candidates[0].clone();
    for v in &candidates[1..] {
        if py::lt(&until, v)? {
            until = v.clone();
        }
    }
    if !py::lt(&until, when)? {
        return Ok(x);
    }
    let mut data = x
        .as_object()
        .cloned()
        .ok_or_else(|| Error::raised("TypeError"))?;
    data.insert("waiting".into(), until);
    let saved = c.put("attempt", &id, &data, None)?;
    work::waited(c, at(&saved, "id")?, Some(when))
}

/// `resume(c)`: work that was cut off, and nothing speaks against it, goes on.
pub fn resume(c: &mut Store) -> Result<(), Error> {
    for t in c.all("ticket")? {
        if at(&t, "state")? != "suspended" {
            continue;
        }
        let id = py::str(at(&t, "id")?);
        faults::aside(c, "ticket", &id, |c| go_on(c, &t))?;
    }
    Ok(())
}

fn go_on(c: &mut Store, t: &Value) -> Result<(), Error> {
    // An examination and the filling in of a ticket start anew by their own rules. So does a
    // comparison of agents.
    if !cut(at(t, "cause")?)?
        || at(t, "role")? != "implementation"
        || truthy(get(t, "experiment")?)
        || why(c, t)?.is_some()
        || readiness::qualification_project(c, &c.need_value("project", at(t, "project")?)?)?
    {
        return Ok(());
    }
    if ending(c, t)? {
        c.wake_by(now() + BEAT);
        return Ok(());
    }
    let last = c.need_value("attempt", at(t, "last_attempt")?)?;
    let id = at(&last, "id")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?
        .to_string();
    let _ = std::fs::remove_file(pulse_path(c, &id));
    if truthy(get(&last, "launching")?) {
        // Its container is gone, so its folder is free.
        let mut data = last
            .as_object()
            .cloned()
            .ok_or_else(|| Error::raised("TypeError"))?;
        data.insert("launching".into(), json!(false));
        c.put("attempt", &id, &data, None)?;
    }
    // A change that was already being checked is finished work. It needs no agent again, unless
    // what it had to keep to has changed since.
    let draft = record_or_empty(c, "checkpoint", get(t, "checkpoint")?)?;
    let version = py::get_opt(t, "version")?.cloned().unwrap_or(json!(0));
    let candidate = get(&draft, "candidate")?;
    let finished = truthy(candidate)
        && py::eq(candidate, get(t, "candidate")?)
        && py::eq(at(&last, "version")?, &version)
        && py::eq(at(&last, "intent")?, &knowledge::pins(c, t, None)?);
    let fields = if finished {
        json!({"drafted": at(t, "checkpoint")?})
    } else {
        json!({})
    };
    work::transition(c, t, "ready", &json!("it was cut off and goes on"), fields)?;
    Ok(())
}
