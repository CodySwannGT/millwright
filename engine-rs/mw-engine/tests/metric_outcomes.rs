//! `metric_outcomes` helpers against outcomes recorded from `engine/metric_outcomes.py` by
//! vectors/metric_outcomes.py: `merged`, `overlap`, `cohort`, `balance`, and `stops` and `timeline`
//! on in-memory projections built with `metric_store::SCHEMA`. Responses compare with key order.

mod common;

use mw_engine::ops::metric_outcomes as mo;
use mw_engine::ops::metric_store;
use mw_store::{Error, FALLBACK};
use rusqlite::{Connection, params};
use serde_json::{Value, json};

fn vectors() -> Value {
    let text = std::fs::read_to_string(
        common::repo().join("engine-rs/mw-engine/tests/vectors/metric_outcomes.json"),
    )
    .unwrap();
    serde_json::from_str(&text).unwrap()
}

fn outcome(result: Result<Value, Error>) -> Value {
    match result {
        Ok(v) if mw_core::canonical(&v).is_err() => json!({"unserializable": true}),
        Ok(v) => json!({ "ok": v }),
        Err(e) if e.code == FALLBACK => json!({"unserializable": true}),
        Err(e) => match e.exception {
            Some(name) => json!({ "raised": name }),
            None => json!({"error": e.code, "message": e.text()}),
        },
    }
}

/// Compare with key order, as the controller would print both.
fn same(actual: &Value, expected: &Value, what: &str) {
    assert_eq!(
        serde_json::to_string(actual).unwrap(),
        serde_json::to_string(expected).unwrap(),
        "{what}"
    );
}

fn projection(facts: &Value) -> Connection {
    let db = Connection::open_in_memory().unwrap();
    db.execute_batch(metric_store::SCHEMA).unwrap();
    for f in facts.as_array().unwrap() {
        let tags = mw_core::canonical(&f["tags"]).unwrap();
        let amount: Option<f64> = f["amount"].as_f64();
        db.execute(
            "INSERT INTO facts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            params![
                f["origin"].as_str().unwrap_or(""),
                f["ref"].as_str().unwrap(),
                f["project"].as_str().unwrap(),
                f["source"].as_str().unwrap(),
                f["metric"].as_str().unwrap(),
                f.get("id").and_then(Value::as_str).unwrap_or("x"),
                f["at"].as_i64().unwrap(),
                amount,
                tags,
                f.get("revision").and_then(Value::as_i64).unwrap_or(1),
                "a".repeat(64),
                1,
            ],
        )
        .unwrap();
    }
    db
}

#[test]
fn helpers_match_python() {
    let v = vectors();
    common::clock(v["clock"].as_i64().unwrap());
    for case in v["merged"].as_array().unwrap() {
        let result = mo::merged(&case["pairs"]).map(|spans| json!(spans));
        same(
            &outcome(result),
            &case["result"],
            &format!("merged {}", case["pairs"]),
        );
    }
    for case in v["overlap"].as_array().unwrap() {
        let spans = |x: &Value| -> Vec<[i64; 2]> { serde_json::from_value(x.clone()).unwrap() };
        let got = mo::overlap(&spans(&case["a"]), &spans(&case["b"]));
        assert_eq!(json!(got), case["result"]);
    }
    for (i, case) in v["cohort"].as_array().unwrap().iter().enumerate() {
        let rows = v["row_sets"][case["rows"].as_str().unwrap()]
            .as_array()
            .unwrap()
            .clone();
        let result = mo::cohort(&rows, &case["a"], case["stamp"].as_i64().unwrap());
        same(
            &outcome(result),
            &case["result"],
            &format!("cohort {i}: {}", case["a"]),
        );
    }
    for (i, case) in v["balance"].as_array().unwrap().iter().enumerate() {
        let rows = case["rows"].as_array().unwrap().clone();
        let result = mo::balance(&rows, "aws", "2026-11");
        same(&outcome(result), &case["result"], &format!("balance {i}"));
    }
    for (i, case) in v["stops"].as_array().unwrap().iter().enumerate() {
        let db = projection(&case["facts"]);
        let result = mo::stops(&db, &case["state"], &case["a"]);
        same(
            &outcome(result),
            &case["result"],
            &format!("stops {i}: {}", case["a"]),
        );
    }
    for (i, case) in v["timeline"].as_array().unwrap().iter().enumerate() {
        let db = projection(&case["facts"]);
        let result = mo::timeline(&db, "p", &case["a"]);
        same(
            &outcome(result),
            &case["result"],
            &format!("timeline {i}: {}", case["a"]),
        );
    }
}
