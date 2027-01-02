//! Millwright's engine in Rust: a faithful port of `engine/controller.py` and the handler modules,
//! with the same responses and the same stored bytes. `invoke` returns `None` whenever Rust must not
//! serve a request, before any effect; the caller then runs the Python engine unchanged. Python stays
//! the reference until every operation has moved (issue #234, engine-rs/PORTING.md).

pub mod ops;
pub mod py;
pub mod pylib;

/// The landing stage of this build (engine-rs/LANDING.md): the groups of engine-rs/landing.json that
/// are switched on. An operation is served only when its owner's group is; an entry point outside
/// `dispatch` runs Rust only when its group is.
pub mod stage {
    include!(concat!(env!("OUT_DIR"), "/stage.rs"));

    /// The name of the last group this build switches on.
    pub fn name() -> &'static str {
        GROUPS[STAGE]
    }

    /// Whether this build serves anything in Rust. The first group carries the code only.
    pub fn any() -> bool {
        reached(1)
    }

    /// Whether the group at `index` of engine-rs/landing.json is switched on.
    // STAGE is 0 in the foundation's build, where this comparison is constant.
    #[allow(clippy::absurd_extreme_comparisons)]
    pub fn reached(index: usize) -> bool {
        index <= STAGE
    }

    fn on(table: &[(&str, usize)], name: &str) -> bool {
        table.iter().any(|(n, group)| *n == name && reached(*group))
    }

    /// Whether the engine module `name` is switched on.
    pub fn module(name: &str) -> bool {
        on(MODULES, name)
    }

    /// Whether the entry point `name` (engine-rs/landing.json `entries`) runs Rust.
    pub fn entry(name: &str) -> bool {
        on(ENTRIES, name)
    }

    /// The groups switched on, first to last.
    pub fn groups() -> &'static [&'static str] {
        &GROUPS[..=STAGE]
    }
}

use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Open, Store, require, safe, stored, uid};
use serde_json::{Value, json};
use std::path::Path;

/// One operation owner: `handle(c, op, args)` for every op in its table.
pub type Handler = fn(&mut Store, &str, &Value) -> Result<Value, Error>;

/// Read operations whose receipts Python forgets when the caller gave no request ID.
const FORGET: &[&str] = &[
    "status",
    "metrics.catalog",
    "metrics.query",
    "metrics.otlp",
    "metrics.compare",
    "metrics.explain",
    "metrics.status",
    "metrics.stops",
    "metrics.timeline",
    "metrics.score",
    "metrics.history",
    "metrics.reconcile",
    "improvement.next",
    "ticket.refine",
    "mission.status",
    "quality.guardrails",
    "ontology.ask",
    "outside.ask",
    "outside.projects",
    "outside.tickets",
    "outside.list",
    "intake.status",
    "intake.past",
    "objective.result",
    "capability.inventory",
    "github.inventory",
    "mission.portfolio",
    "list",
    "record",
    "explain",
    "history",
    "backup.receipt",
    "evidence",
    "audit.verify",
    "tick",
    "dispatch",
    "logs",
    "workspace.list",
];

/// A call into Python code that is not ported yet. Reaching it sends the request back to Python.
/// Allowed only while porting: the binary dispatches to Rust in production only when no
/// `pending(...)` call remains (`grep -rn 'pending(' mw-engine/src` finds none).
pub fn pending(what: &str) -> Error {
    Error::new(FALLBACK, format!("{PENDING}{what}"))
}

const PENDING: &str = "not ported yet: ";

/// `op` cannot run here: its owner's group is not switched on in this stage (`HELD`), or it has no
/// Rust owner at all (`PENDING`). Either way the request goes to Python, before any effect.
pub fn unserved(op: &str) -> Error {
    if ops::owned(op) {
        Error::new(FALLBACK, format!("{HELD}{op}"))
    } else {
        pending(op)
    }
}

const HELD: &str = "held for a later stage: ";

/// Python modules with a change since their port that Rust hands to Python (engine-rs/routed.json,
/// where each entry names the change). `tests/sources.rs` keeps the two lists equal.
pub const ROUTED: &[&str] = &["faster_checks", "guardrail_look"];

/// A path that reaches a routed change: the request goes to Python before any effect, and the
/// fallback record names the module, so how often Python still serves it can be counted.
pub fn routed(module: &'static str) -> Error {
    debug_assert!(ROUTED.contains(&module), "{module} is not in ROUTED");
    Error::new(FALLBACK, format!("{ROUTING}{module}"))
}

const ROUTING: &str = "routed to Python: ";

/// `Context.call`: run an operation inside the current request. An operation without a Rust
/// handler cannot run here; `ops::served` keeps such requests with Python from the start.
pub fn call(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    match ops::handler(op) {
        Some(handle) => handle(c, op, a),
        None => Err(unserved(op)),
    }
}

/// Why Rust handed a request to Python, before any effect. Codes name a cause, never a value from
/// the request or the home, so the binary can count fallbacks without recording user data.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Decline {
    /// The request has no string `op`: Python's `q["op"]` decides how that fails.
    Malformed,
    /// The service poll (`--service-poll`), still Python's.
    Timer,
    /// The operation, or one it declares that it calls, has no Rust owner.
    Unported,
    /// The operation, or one it declares that it calls, has an owner whose group this stage does
    /// not switch on (engine-rs/LANDING.md): expected while the series lands, and counted apart.
    Staged,
    /// A request reached, partway and before any effect, an operation whose group this stage
    /// does not switch on (`unserved`). After an effect the request fails instead.
    Held,
    /// A restricted worker or enrollment token other than an inspection token.
    Restricted,
    /// Operations kept with Python on purpose (health, tick, setup, worker slots).
    PythonOnly,
    /// The store cannot be opened by Rust yet (the static cause from `mw_store::Open::Python`).
    Store(&'static str),
    /// A `pending(...)` call: Python code not ported yet.
    Pending,
    /// Input or stored state Rust cannot represent exactly (a `FALLBACK` error).
    Inexact,
    /// A path that reaches a change of this Python module that is not ported (`routed`).
    Routed(&'static str),
}

impl Decline {
    /// A short stable code for counting: lowercase words joined by `_`.
    pub fn code(&self) -> String {
        match self {
            Decline::Malformed => "malformed".into(),
            Decline::Timer => "timer".into(),
            Decline::Unported => "unported".into(),
            Decline::Staged => "staged".into(),
            Decline::Held => "held".into(),
            Decline::Restricted => "restricted".into(),
            Decline::PythonOnly => "python_only".into(),
            Decline::Store(why) => {
                let words: Vec<String> = why
                    .split(|c: char| !c.is_ascii_alphanumeric())
                    .filter(|w| !w.is_empty())
                    .map(str::to_ascii_lowercase)
                    .collect();
                format!("store_{}", words.join("_"))
            }
            Decline::Pending => "pending".into(),
            Decline::Inexact => "inexact".into(),
            Decline::Routed(module) => format!("routed_{module}"),
        }
    }
}

/// Serve one controller request in Rust, or return `None` to hand it to Python before any effect.
/// `root` is the installed package, `home` the private MW_HOME, `timer` the service poll.
pub fn invoke(q: &Value, root: &Path, home: &Path, timer: bool) -> Option<Value> {
    dispatch(q, root, home, timer).ok()
}

/// `invoke`, saying why when Rust declines. `Err` always comes before any effect.
pub fn dispatch(q: &Value, root: &Path, home: &Path, timer: bool) -> Result<Value, Decline> {
    mw_store::reset_test_ids();
    let op = q
        .get("op")
        .and_then(Value::as_str)
        .ok_or(Decline::Malformed)?;
    if timer {
        return Err(Decline::Timer);
    }
    if !ops::served(op) {
        return Err(if ops::owned_closure(op) {
            Decline::Staged
        } else {
            Decline::Unported
        });
    }
    // Restricted workers and enrollment tokens are still Python's; inspection tokens
    // (`access.authorize`) and the keys of places outside the factory (`outside.authorize`) are
    // served here. `help` is answered before any of that, for every caller.
    let restricted =
        q.get("restricted").is_some_and(py::truthy) || q.get("token").is_some_and(|t| !t.is_null());
    // `str(q.get("token", "")).startswith(...)`: only a string can start that way.
    let token = q
        .get("token")
        .and_then(Value::as_str)
        .filter(|_| restricted);
    let caller = match token {
        Some(t) if t.starts_with("inspect:") => Some(Caller::Inspector(t)),
        Some(t) if t.starts_with(ops::outside::PREFIX) => Some(Caller::Outside(t)),
        _ => None,
    };
    if restricted && op != "help" && caller.is_none() {
        return Err(Decline::Restricted);
    }
    if matches!(
        op,
        "health" | "tick" | "worker.capacity" | "worker.chunk" | "setup"
    ) {
        return Err(Decline::PythonOnly);
    }
    // `Path(os.environ["MW_HOME"]).resolve()` (engine/controller.py): stored paths, such as a
    // project's mirrors, name the resolved home even when MW_HOME passes through a symbolic link.
    let resolved = home
        .to_str()
        .and_then(|h| ops::embedded::realpath_with(h, false).ok())
        .ok_or(Decline::Inexact)?;
    let home = resolved.as_path();
    let a = match q.get("args") {
        None => json!({}),
        Some(a) => a.clone(),
    };
    if !(a.is_object() && q.get("schema").is_some_and(|s| py::eq(s, &json!(1)))) {
        return Ok(outer(q, &Error::new("schema", "")));
    }
    let req = match q.get("request") {
        Some(v) if py::truthy(v) => match v.as_str() {
            Some(s) => s.to_string(),
            None => return Ok(outer(q, &Error::new("invalid_id", ""))),
        },
        _ => uid(),
    };
    if let Err(e) = safe(&req) {
        return Ok(outer(q, &e));
    }
    let base = json!({
        "schema": 1, "request": req, "target": op, "ok": true, "reason": "ok", "next": null,
        "evidence": [], "revision": 0, "instance": null,
    });
    if op == "help" {
        let mut r = base;
        r["result"] = ops::operations::help(root);
        return Ok(r);
    }
    let has_request = q.get("request").is_some();
    let storage_preview = op == "workspace.storage" && a.get("approve").is_none();
    // Somebody outside may ask long questions. They read beside the factory's work and never hold
    // it up.
    let outsider = matches!(caller, Some(Caller::Outside(_)));
    let snapshot = (!restricted
        && !has_request
        && (matches!(op, "record" | "list" | "backup.receipt") || storage_preview))
        || (outsider
            && !has_request
            && matches!(op, "outside.ask" | "outside.projects" | "outside.tickets"));
    let mut store = match Store::open(home, root, &req, snapshot) {
        Open::Ready(s) => s,
        Open::Python(why) => return Err(Decline::Store(why)),
        // Python opens the Context outside its handled block: these reach the outer handler.
        Open::Failed(e) => return Ok(outer(q, &e)),
    };
    let mut r = base;
    r["instance"] = json!(store.instance);
    let outcome = serve(&mut store, q, op, &a, &req, has_request, caller, &mut r);
    match outcome {
        Ok(v) => Ok(v),
        Err(e) if e.code == FALLBACK => {
            store.rollback();
            let routed = e
                .message
                .strip_prefix(ROUTING)
                .and_then(|m| ROUTED.iter().find(|r| **r == m));
            if store.committed.load(std::sync::atomic::Ordering::SeqCst) {
                // Python would do again what this request already committed. Every hand-over
                // must come before any effect; this one did not, so the request fails instead.
                let code = if routed.is_some() {
                    "routed_after_effect"
                } else {
                    "fallback_after_effect"
                };
                return Ok(failure(r, &Error::new(code, e.message)));
            }
            Err(if let Some(module) = routed {
                Decline::Routed(module)
            } else if e.message.starts_with(PENDING) {
                Decline::Pending
            } else if e.message.starts_with(HELD) {
                Decline::Held
            } else {
                Decline::Inexact
            })
        }
        Err(e) => {
            store.rollback();
            if e.exception.is_some() {
                Ok(outer(q, &e))
            } else {
                Ok(failure(r, &e))
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn serve(
    c: &mut Store,
    q: &Value,
    op: &str,
    a: &Value,
    req: &str,
    has_request: bool,
    caller: Option<Caller>,
    r: &mut Value,
) -> Result<Value, Error> {
    let target = match q.get("target") {
        None => Value::String(c.instance.clone()),
        Some(t) => t.clone(),
    };
    require(target == json!(c.instance), "wrong_instance", "")?;
    let mut a = a.clone();
    let grant = match caller {
        Some(Caller::Inspector(token)) => Some(ops::access::authorize(c, token, op, &mut a)?),
        Some(Caller::Outside(token)) => {
            ops::outside::authorize(c, token, op)?;
            None
        }
        None => None,
    };
    let a = &a;
    let key = match caller {
        Some(Caller::Inspector(token) | Caller::Outside(token)) => {
            let hashed = digest(&json!(token)).map_err(|_| Error::raised("ValueError"))?;
            format!("{}/{}/{}/{}", c.role, c.actor, hashed, req)
        }
        None => format!("{}/{}/{}", c.role, c.actor, req),
    };
    let fp =
        digest(&json!([op, a, c.instance, c.role])).map_err(|_| Error::raised("ValueError"))?;
    if let Some((fingerprint, response)) = c.request_receipt(&key)? {
        require(fp == fingerprint, "request_conflict", "")?;
        let Some(response) = response else {
            return Err(Error::new(
                "reconcile",
                "Operation crossed a durable boundary. Inspect history before retrying.",
            ));
        };
        let receipt = stored(&response)?;
        if op == "restore" || op == "restore.checked" {
            return ops::ops::readback(c, receipt);
        }
        return Ok(receipt);
    }
    if !c.snapshot {
        c.request_start(&key, &fp)?;
    }
    let mut result = call(c, op, a)?;
    if let (Some(grant), "inspector") = (&grant, c.role.as_str()) {
        result = ops::access::filter_result(grant, op, result)?;
    }
    r["instance"] = json!(c.instance);
    r["result"] = result.clone();
    r["revision"] = match &result {
        Value::Object(m) => m.get("rev").cloned().unwrap_or(json!(0)),
        _ => json!(0),
    };
    if let Value::Object(m) = &result {
        r["evidence"] = m.get("evidence").cloned().unwrap_or(json!([]));
    }
    if matches!(caller, Some(Caller::Outside(_))) {
        ops::outside::used(c)?;
    }
    if c.in_transaction() && !c.snapshot {
        if FORGET.contains(&op) && !has_request {
            c.request_forget(&key)?;
        } else {
            let text = canonical(r).map_err(|_| Error::raised("ValueError"))?;
            c.request_finish(&key, &text)?;
        }
        c.unlock()?;
    }
    Ok(r.clone())
}

/// Who a restricted request with a token Rust serves comes from.
#[derive(Clone, Copy)]
enum Caller<'a> {
    /// An inspection token (`access.authorize`).
    Inspector(&'a str),
    /// The key of a place outside the factory (`outside.authorize`).
    Outside(&'a str),
}

/// `controller.invoke`'s handled failure: `core.Error` inside the request.
fn failure(mut r: Value, e: &Error) -> Value {
    r["ok"] = json!(false);
    r["reason"] = json!(e.code);
    r["message"] = json!(e.text());
    r["next"] = json!(
        e.next
            .as_deref()
            .unwrap_or("Review status, inputs and governing revisions.")
    );
    r
}

/// `controller.py`'s outer handler: any other exception, or an error before the request began.
fn outer(q: &Value, e: &Error) -> Value {
    let request = match q.get("request") {
        Some(v) if py::truthy(v) => v.clone(),
        _ => json!(uid()),
    };
    json!({
        "schema": 1, "ok": false, "request": request, "target": q.get("op").cloned().unwrap_or(Value::Null),
        "evidence": [], "revision": null, "instance": null, "reason": e.code,
        "message": match &e.exception { Some(name) => name.clone(), None => e.text().to_string() },
        "next": "Check arguments and doctor.",
    })
}
