//! `engine/delivery_stack.py`: a check on top of a ticket of the same project that has not landed
//! yet.
//!
//! The upper ticket is built on the lower one's candidate, and its check is worked out as if the
//! lower one had landed. When it is the upper one's turn, everything is worked out again from
//! what is really there. The result counts only if it is the same. Otherwise the draft moves on
//! and is checked again.

use super::{assurance, code_review, delivery, delivery_readiness, work};
use crate::py::{self, at, truthy};
use mw_core::digest;
use mw_store::{Error, Store};
use serde_json::{Map, Value, json};

pub const OPEN: [&str; 3] = ["verifying", "integrating", "staging"];

fn get<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    Ok(py::get_opt(v, key)?.unwrap_or(&Value::Null))
}

fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// `c.get(kind, x or "", {})`.
fn record_or_empty(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    let id = if truthy(id) { id.clone() } else { json!("") };
    Ok(c.get_value(kind, &id)?.unwrap_or_else(|| json!({})))
}

/// `key(t, spec, manifest, history)`: what the result of a check stands for.
pub fn key(t: &Value, spec: &Value, manifest: &Value, history: &Value) -> Result<Value, Error> {
    let v = json!([
        assurance::keyed(spec)?,
        manifest,
        history,
        get(t, "design")?,
        get(t, "scenario")?,
        get(t, "dependencies")?,
    ]);
    Ok(json!(digest(&v).map_err(|_| Error::raised("ValueError"))?))
}

/// `mark(cid)`: stands for the release of a ticket below. Its real id contains the result of
/// that ticket's check.
pub fn mark(cid: &Value) -> Result<String, Error> {
    Ok(format!("on:{}", text(cid)?))
}

/// `landed(c, cid)`: whether the ticket below is through: in the project's branch, released and
/// active.
pub fn landed(c: &Store, cid: &Value) -> Result<bool, Error> {
    let cand = c.need_value("candidate", cid)?;
    let d = c
        .get_value("deployment", at(&cand, "project")?)?
        .unwrap_or_else(|| json!({}));
    let active = get(&d, "active")?;
    if !truthy(active) {
        return Ok(false);
    }
    let release = c.need_value("release", active)?;
    Ok(py::eq(at(at(&release, "manifest")?, "candidate")?, cid))
}

/// `standing(c, cid)`: whether this candidate may still land the way it is, and so may
/// everything below it.
pub fn standing(c: &Store, cid: &Value) -> Result<bool, Error> {
    let cand = c.get_value("candidate", cid)?.unwrap_or_else(|| json!({}));
    let t = record_or_empty(c, "ticket", get(&cand, "ticket")?)?;
    let x = record_or_empty(c, "attempt", get(&cand, "attempt")?)?;
    let proof = c.get_value("proof", cid)?.unwrap_or_else(|| json!({}));
    if !py::eq(get(&t, "candidate")?, cid) || !py::eq(get(&t, "attempt")?, at(&cand, "attempt")?) {
        return Ok(false);
    }
    let state = at(&t, "state")?;
    if !OPEN.iter().any(|s| state == *s)
        || truthy(get(&t, "hold")?)
        || !truthy(&x)
        || !work::working(&x)?
    {
        return Ok(false);
    }
    let checked = get(&proof, "state")?;
    if !(checked.is_null() || checked == "running" || checked == "passed") {
        return Ok(false);
    }
    let on = get(&cand, "on")?;
    if truthy(on) && !landed(c, on)? {
        return standing(c, on);
    }
    let now = delivery::heads(&c.need_value("project", at(&cand, "project")?)?)?;
    let pins = at(&cand, "pins")?;
    let Value::Object(bases) = at(&cand, "bases")? else {
        return Err(Error::raised("AttributeError"));
    };
    let Value::Object(heads) = &now else {
        return Err(Error::raised("AttributeError"));
    };
    if heads.len() != bases.len() || !heads.keys().all(|k| bases.contains_key(k)) {
        return Ok(false);
    }
    for (n, base) in bases {
        let head = py::item(&now, n)?;
        if !(py::eq(head, base) || py::eq(head, py::item(pins, n)?)) {
            return Ok(false);
        }
    }
    Ok(true)
}

/// `base(c, t, attempt)`: the candidate this attempt builds on, if that may still land. Only one
/// that waits for its turn can do so.
pub fn base(c: &Store, t: &Value, attempt: &Value) -> Result<Option<Value>, Error> {
    let on = get(t, "on")?;
    if truthy(on)
        && truthy(get(&c.need_value("attempt", attempt)?, "automatic")?)
        && standing(c, on)?
    {
        return Ok(Some(on.clone()));
    }
    Ok(None)
}

/// `apart(c, cid)`: whether another check of this project can run beside the one of this
/// candidate. Not when they share a place outside, and not when a ticket waits for a review by
/// others between its check and its landing.
pub fn apart(c: &Store, cid: &Value) -> Result<bool, Error> {
    let cand = c.need_value("candidate", cid)?;
    let plan = get(&c.need_value("proof", cid)?, "plan")?.clone();
    let plan = if truthy(&plan) { plan } else { json!({}) };
    if !truthy(&plan) || truthy(get(&plan, "remote")?) {
        return Ok(false);
    }
    let environment = py::get_opt(&plan, "environment")?
        .cloned()
        .unwrap_or(json!({}));
    if get(&environment, "adapter")? == "orchard" {
        return Ok(false);
    }
    let p = c.need_value("project", at(&cand, "project")?)?;
    Ok(!truthy(&code_review::policy(at(&p, "policy")?)?))
}

/// `below(c, cand)`: the candidates this one waits for, the lowest first.
pub fn below(c: &Store, cand: &Value) -> Result<Vec<Value>, Error> {
    let mut rows = Vec::new();
    let mut cand = cand.clone();
    loop {
        let on = get(&cand, "on")?.clone();
        if !truthy(&on) || landed(c, &on)? {
            break;
        }
        cand = c.need_value("candidate", &on)?;
        rows.insert(0, cand.clone());
    }
    Ok(rows)
}

/// `waits(c, cand)`: whether a ticket below is still on its way. False also when it has failed:
/// then this draft has to move.
pub fn waits(c: &Store, cand: &Value) -> Result<bool, Error> {
    let on = get(cand, "on")?;
    Ok(truthy(on) && !landed(c, on)? && standing(c, on)?)
}

fn put(c: &Store, kind: &str, id: &str, data: Value) -> Result<Value, Error> {
    let Value::Object(data) = data else {
        return Err(Error::raised("TypeError"));
    };
    c.put(kind, id, &data, None)
}

fn merged(base: &Value, fields: Value) -> Value {
    py::merge(base, fields)
}

/// `assumed(c, cand)`: as if every ticket below had landed. Nothing of this is kept.
pub fn assumed<R>(
    c: &mut Store,
    cand: &Value,
    f: impl FnOnce(&mut Store) -> Result<R, Error>,
) -> Result<R, Error> {
    let rows = below(c, cand)?;
    if rows.is_empty() {
        return f(c);
    }
    c.db()
        .execute_batch("savepoint assumed")
        .map_err(py::sql_error)?;
    let outcome = (|| {
        for x in &rows {
            let p = c.need_value("project", at(x, "project")?)?;
            let t = c.need_value("ticket", at(x, "ticket")?)?;
            let manifest = delivery::recipe(c, x, &p, &t, false)?.1;
            let pid = text(at(&p, "id")?)?.to_string();
            let d = c
                .get("deployment", &pid)?
                .unwrap_or_else(|| json!({"sequence": 0}));
            let id = mark(at(x, "id")?)?;
            put(
                c,
                "release",
                &id,
                json!({"project": pid, "manifest": manifest, "state": "active"}),
            )?;
            let sequence = py::add(at(&d, "sequence")?, &json!(1))?;
            put(
                c,
                "deployment",
                &pid,
                merged(
                    &d,
                    json!({"active": id, "pending": null, "sequence": sequence}),
                ),
            )?;
            let xid = text(at(x, "id")?)?.to_string();
            let pr = c.get("pr", &xid)?.unwrap_or_else(|| json!({}));
            put(
                c,
                "pr",
                &xid,
                merged(
                    &pr,
                    json!({"project": pid, "ticket": at(x, "ticket")?, "pins": at(x, "pins")?, "state": "landed"}),
                ),
            )?;
        }
        f(c)
    })();
    c.db()
        .execute_batch("rollback to assumed")
        .map_err(py::sql_error)?;
    c.db()
        .execute_batch("release assumed")
        .map_err(py::sql_error)?;
    outcome
}

/// `foreseen(c, cand, t, spec, manifest, history)`: the key that the check had while the ticket
/// below was only assumed to land. None if something else is there.
pub fn foreseen(
    c: &Store,
    cand: &Value,
    t: &Value,
    spec: &Value,
    manifest: &Value,
    history: &Value,
) -> Result<Value, Error> {
    let previous = at(manifest, "previous")?;
    let previous = if truthy(previous) {
        previous.clone()
    } else {
        json!("")
    };
    let previous = c.get_value("release", &previous)?;
    let on = get(cand, "on")?;
    let Some(previous) = previous.filter(|p| truthy(on) && truthy(p)) else {
        return Ok(Value::Null);
    };
    if !py::eq(at(at(&previous, "manifest")?, "candidate")?, on) {
        return Ok(Value::Null);
    }
    key(
        t,
        spec,
        &merged(manifest, json!({"previous": mark(on)?})),
        history,
    )
}

/// `settle(c, cand)`: bind the result to the release that is really there now. False if what was
/// checked is not what would land.
pub fn settle(c: &mut Store, cand: &Value) -> Result<bool, Error> {
    let on = get(cand, "on")?.clone();
    if truthy(&on) && !landed(c, &on)? {
        return Ok(false);
    }
    let run = c.need_value("proof", at(cand, "id")?)?;
    let (t, _, spec, manifest, history, real) = delivery::preflight(c, cand, true)?;
    if py::eq(at(&run, "key")?, &real) {
        return Ok(true);
    }
    if !py::eq(
        at(&run, "key")?,
        &foreseen(c, cand, &t, &spec, &manifest, &history)?,
    ) {
        return Ok(false);
    }
    let mut fields = Map::new();
    fields.insert("key".into(), real);
    fields.insert(
        "manifest".into(),
        merged(
            at(&run, "manifest")?,
            json!({"previous": at(&manifest, "previous")?}),
        ),
    );
    fields.insert(
        "evidence".into(),
        json!(py::iterate(at(&run, "evidence")?)?),
    );
    fields.insert(
        "foreseen".into(),
        json!({"key": at(&run, "key")?, "on": at(cand, "on")?}),
    );
    let mut bound = merged(&run, Value::Object(fields));
    if truthy(at(&run, "passed")?) {
        // The first seal names the key that was foreseen. It stays in the evidence.
        delivery_readiness::seal(c, &mut bound)?;
    }
    let rid = text(at(&run, "run")?)?.to_string();
    put(c, "verification", &rid, bound.clone())?;
    let cid = text(at(cand, "id")?)?.to_string();
    put(c, "proof", &cid, bound)?;
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Twin, show};

    /// A line of candidates on top of each other, with one below that has landed, and for each
    /// reason a candidate may no longer land, one that it holds for. The project has no
    /// repositories, so its heads are read without Git.
    const SEED: &str = r#"
c = Context(home, "seed")
c.put("project", "shop", dict(policy={}, mirrors={}, branch="main"))
c.put("project", "reviewed", dict(policy=dict(code_review=dict(provider="github")), mirrors={}, branch="main"))
c.put("release", "r0", dict(project="shop", manifest=dict(candidate="c0"), state="active"))
c.put("deployment", "shop", dict(active="r0", sequence=3))
def cand(i, on=None, state="verifying", project="shop", proof="running", plan=None, driver=1, automatic=True, **k):
    c.put("candidate", i, dict(dict(project=project, ticket="t-" + i, attempt="x-" + i, bases={}, pins={}),
                               **({"on": on} if on else {})))
    c.put("ticket", "t-" + i, dict(dict(project=project, state=state, candidate=i, attempt="x-" + i), **k))
    c.put("attempt", "x-" + i, dict(ticket="t-" + i, state="active", automatic=automatic, driver=driver))
    if proof:
        c.put("proof", i, dict(state=proof, plan=plan if plan is not None else dict(environment=dict(adapter="docker"))))
cand("c0", state="completed")
cand("c1")
cand("c2", on="c1")
cand("c3", on="c2", proof=None)
cand("c4", on="c0")
cand("held", hold="tracker")
cand("failed", proof="failed")
cand("gone", driver=2**31 - 2)
cand("waiting", automatic=False)
cand("landing", state="completed")
cand("on-failed", on="failed")
cand("remote", plan=dict(remote=True))
cand("orchard", plan=dict(environment=dict(adapter="orchard")))
cand("noplan", plan={})
cand("review", project="reviewed")
c.put("ticket", "t-moved", dict(project="shop", state="verifying", candidate="other", attempt="x-c1"))
c.put("candidate", "moved", dict(project="shop", ticket="t-moved", attempt="x-c1", bases={}, pins={}))
c.put("release", "r9", dict(project="shop", manifest=dict(candidate="c1")))
c.unlock()
c.close()
"#;

    const CANDS: [&str; 16] = [
        "c0",
        "c1",
        "c2",
        "c3",
        "c4",
        "held",
        "failed",
        "gone",
        "waiting",
        "landing",
        "on-failed",
        "remote",
        "orchard",
        "noplan",
        "review",
        "moved",
    ];

    #[test]
    fn matches_python() {
        let twin = Twin::new();
        twin.python(SEED);
        let cands = serde_json::to_string(&CANDS).expect("json");
        let code = format!(
            "import delivery_stack as s\nc = Context(home, 'r')\n\
             for i in {cands}:\n\
             \x20   x = c.need('candidate', i)\n\
             \x20   show(lambda: s.mark(i))\n\
             \x20   show(lambda: s.landed(c, i))\n\
             \x20   show(lambda: s.standing(c, i))\n\
             \x20   show(lambda: [y['id'] for y in s.below(c, x)])\n\
             \x20   show(lambda: s.waits(c, x))\n\
             \x20   show(lambda: s.apart(c, i))\n\
             \x20   show(lambda: s.base(c, dict(on=i), 'x-c1'))\n\
             \x20   show(lambda: s.base(c, dict(on=i), 'x-waiting'))\n\
             \x20   for previous in ('r0', 'r9', None):\n\
             \x20       show(lambda: s.foreseen(c, x, dict(design='d'), dict(checks=[]), dict(previous=previous), []))\n\
             show(lambda: s.standing(c, 'none'))\n\
             show(lambda: s.key(dict(scenario='s'), dict(checks=[]), dict(previous='on:c1'), dict(a=1)))\n"
        );
        let want = twin.python(&code);
        let c = twin.store();
        let mut got = Vec::new();
        for i in CANDS {
            let id = json!(i);
            let x = c.need_value("candidate", &id).expect("candidate");
            got.push(show(mark(&id).map(Value::String)));
            got.push(show(landed(&c, &id).map(Value::Bool)));
            got.push(show(standing(&c, &id).map(Value::Bool)));
            got.push(show(
                below(&c, &x)
                    .and_then(|rows| {
                        rows.iter()
                            .map(|y| Ok(at(y, "id")?.clone()))
                            .collect::<Result<Vec<_>, Error>>()
                    })
                    .map(Value::Array),
            ));
            got.push(show(waits(&c, &x).map(Value::Bool)));
            got.push(show(apart(&c, &id).map(Value::Bool)));
            for attempt in ["x-c1", "x-waiting"] {
                got.push(show(
                    base(&c, &json!({"on": i}), &json!(attempt)).map(|v| v.unwrap_or(Value::Null)),
                ));
            }
            for previous in [json!("r0"), json!("r9"), Value::Null] {
                let manifest = json!({"previous": previous});
                got.push(show(foreseen(
                    &c,
                    &x,
                    &json!({"design": "d"}),
                    &json!({"checks": []}),
                    &manifest,
                    &json!([]),
                )));
            }
        }
        got.push(show(standing(&c, &json!("none")).map(Value::Bool)));
        got.push(show(key(
            &json!({"scenario": "s"}),
            &json!({"checks": []}),
            &json!({"previous": "on:c1"}),
            &json!({"a": 1}),
        )));
        assert_eq!(want, got);
        let text = Value::Array(got).to_string();
        for seen in [
            "[\"c1\",\"c2\"]",
            "\"ok\":true",
            "\"ok\":false",
            "\"ok\":\"c1\"",
        ] {
            assert!(text.contains(seen), "{seen}: {text}");
        }
    }
}
