//! `engine/readiness_operations.py` against vectors recorded from Python
//! (tests/vectors/readiness_operations.py).

mod common;

use mw_engine::ops::readiness_operations as ro;
use serde_json::json;

#[test]
fn readiness_operations_match_python() {
    common::check("readiness_operations", |name, a, c| {
        let store = || c.expect("a home");
        Ok(match name {
            "order" => json!(ro::order(store(), a[0].as_str().unwrap(), &a[1])?),
            "fresh" => json!(ro::fresh(&a[0], &a[1])?),
            "grant" => json!(ro::grant(
                store(),
                &a[0],
                &a[1],
                a[2].as_str().unwrap(),
                a[3].as_object().unwrap(),
                a.get(4),
            )?),
            "broker_read" => ro::broker_read(store(), &a[0], &a[1])?,
            "read_verdict" => ro::read_verdict(&a[0], a[1].as_i64().unwrap())?,
            "route_action" => ro::route_action(store(), &a[0], &a[1], &a[2])?,
            "integration" => json!(ro::integration(store(), &a[0], &a[1], &a[2])?),
            "worker" => ro::worker(store(), &a[0], &a[1])?,
            "automation" => json!(ro::automation(store(), &a[0])?),
            "signed_record" => json!(ro::signed_record(store(), &a[0])?),
            "readback_scope" => json!(ro::readback_scope(store(), &a[0], &a[1], &a[2])?),
            "delivery" => ro::delivery(store(), &a[0], a.get(1).is_none_or(|v| v == &json!(true)))?,
            "assess" => json!(ro::assess(store(), &a[0], &a[1])?),
            other => panic!("no Rust call for {other}"),
        })
    });
}
