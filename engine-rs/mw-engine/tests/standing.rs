//! `engine/standing.py` against vectors recorded from Python (tests/vectors/standing.py).

mod common;

use mw_engine::ops::standing as s;
use serde_json::{Value, json};

#[test]
fn standing_matches_python() {
    common::check_mut("standing", |name, a, mut c| {
        let store = || &**c.as_ref().expect("a home");
        Ok(match name {
            "numeric" => json!(s::numeric(&a[0])?),
            "validate" => {
                s::validate(store(), &a[0])?;
                Value::Null
            }
            "index" => {
                s::index(store())?;
                Value::Null
            }
            "check_event" => {
                s::check_event(store(), &a[0], &a[1], &a[2], &a[3])?;
                Value::Null
            }
            "rows" => json!(s::rows(store(), &a[0], a.get(1))?),
            "rate_window" => {
                let (rows, guards, pending) =
                    s::rate_window(&a[0], a[1].as_array().unwrap(), &a[2], &a[3])?;
                let guards: Vec<Value> = guards.into_iter().map(|(k, n)| json!([k, n])).collect();
                json!([rows, guards, pending])
            }
            "annotate" => s::annotate(&a[0], &a[1], &a[2], &a[3])?,
            "blocked" => {
                let seen = a[1].clone();
                json!(s::blocked(store(), &a[0], |other| {
                    let key = other["id"].as_str().unwrap_or_default();
                    seen.get(key)
                        .cloned()
                        .ok_or_else(|| mw_store::Error::raised("KeyError"))
                })?)
            }
            "experiment_blocker" => json!(s::experiment_blocker(store(), &a[0], a.get(1))?),
            "watch" => {
                s::watch(store(), &a[0])?;
                Value::Null
            }
            "advisor_available" => json!(s::advisor_available(store(), &a[0])?),
            "queue_advice" => {
                let c = c.as_deref_mut().expect("a home");
                json!(s::queue_advice(c, &a[0], &a[1])?)
            }
            "current_advice" => json!(s::current_advice(store(), &a[0])?),
            other => panic!("no Rust call for {other}"),
        })
    });
}
