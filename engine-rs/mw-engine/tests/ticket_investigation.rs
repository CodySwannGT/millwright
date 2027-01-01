//! `engine/ticket_investigation.py` against vectors recorded from Python
//! (tests/vectors/ticket_investigation.py).

mod common;

use mw_engine::ops::ticket_investigation as ti;
use serde_json::{Value, json};

fn list(v: Option<&Value>) -> Vec<Value> {
    v.and_then(Value::as_array).cloned().unwrap_or_default()
}

fn given(v: Option<&Value>) -> Option<&Value> {
    v.filter(|v| !v.is_null())
}

#[test]
fn ticket_investigation_matches_python() {
    common::check("ticket_investigation", |name, a, c| {
        let store = || c.expect("a home");
        Ok(match name {
            "validate" => {
                ti::validate(&a[0])?;
                Value::Null
            }
            "mapped_outcomes" => common::sorted(ti::mapped_outcomes(&a[0], &list(a.get(1)))?),
            "suggest" => ti::suggest(&a[0], &a[1], &list(a.get(2)))?,
            "draft" => ti::draft(&a[0], &a[1], &list(a.get(2)), given(a.get(3)))?,
            "episode_for" => json!(ti::episode_for(store(), &a[0])?),
            "witnessed" => json!(ti::witnessed(store(), &a[0], given(a.get(1)))?),
            "missing_inputs" => json!(ti::missing_inputs(store(), &a[0])?),
            "current" => ti::current(store(), &a[0], &a[1])?,
            "query" => json!(ti::query(&a[0], &a[1])?),
            "index_links" => {
                ti::index_links(store())?;
                Value::Null
            }
            "linked" => ti::linked(store(), a[0].clone())?,
            "tracker_signals" => {
                let (signals, more) = ti::tracker_signals(store(), &a[0], &a[1])?;
                json!([signals, more])
            }
            other => panic!("no Rust call for {other}"),
        })
    });
}
