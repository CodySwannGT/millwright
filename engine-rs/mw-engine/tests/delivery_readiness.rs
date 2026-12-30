//! `engine/delivery_readiness.py` against vectors recorded from Python
//! (tests/vectors/delivery_readiness.py). One test function: it sets the seeded IDs once.

mod common;

use mw_engine::ops::delivery_readiness as dr;
use mw_store::{Error, Store};
use serde_json::{Value, json};
use std::path::Path;

fn run(name: &str, a: &Value, c: Option<&mut Store>) -> Result<Value, Error> {
    let mut c = c;
    let mut store = || c.take().expect("a home");
    Ok(match name {
        "validate" => {
            dr::validate(&a[0])?;
            Value::Null
        }
        "explicit" => json!(dr::explicit(&a[0])?),
        "enroll" => dr::enroll(&a[0], a.get(1))?,
        "contract" => dr::contract(&a[0])?,
        "start" => {
            let start = dr::start();
            json!([
                mw_core::digest(&json!(start)).unwrap(),
                start.chars().count()
            ])
        }
        "wrap" => {
            let c = store();
            mw_store::reset_test_ids();
            let art = c.home.join(a[0].as_str().unwrap());
            let (command, token) = dr::wrap(&art, &a[1], &a[2], a[3] == json!(true))?;
            json!([command, token])
        }
        "unwrap" => {
            let (text, prep) = dr::unwrap(&a[0], a[1].as_str().unwrap())?;
            json!([text, prep])
        }
        "browser" => dr::browser(
            a[0].as_str().unwrap(),
            a[1].as_str().unwrap(),
            Path::new(a[2].as_str().unwrap()),
            &a[3],
        )?,
        "confirm_staging" => {
            dr::confirm_staging(&a[0], &a[1])?;
            Value::Null
        }
        "attach_commands" => {
            let mut spec = a[0].clone();
            dr::attach_commands(&mut spec, &a[1])?;
            spec
        }
        "observations" => json!(dr::observations(&a[0])?),
        "receipt" => json!(String::from_utf8(dr::receipt(&a[0])?).unwrap()),
        "seal" => {
            let mut run = a[0].clone();
            dr::seal(store(), &mut run)?;
            run
        }
        "confirm" => {
            dr::confirm(store(), &a[0], &a[1])?;
            Value::Null
        }
        "record" => {
            dr::record(store(), &a[0], &a[1])?;
            Value::Null
        }
        "failed" => json!(dr::failed(store(), &a[0])?),
        "assess" => dr::assess(store(), &a[0])?,
        other => panic!("no Rust call for {other}"),
    })
}

#[test]
fn delivery_readiness_matches_python() {
    let v = common::vectors("delivery_readiness");
    // SAFETY: this test binary has one test; nothing else reads the environment concurrently.
    unsafe { std::env::set_var("MW_SHADOW_SEED", "vectors") };
    let mut failures = Vec::new();
    let cases = v["cases"].as_array().unwrap();
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let fname = case["fn"].as_str().unwrap();
        let tmp = common::scratch("delivery_readiness");
        let (got, state) = if case.get("records").is_some() {
            let mut c = common::home(&tmp.0, &case["records"], &case["files"]);
            let got = common::outcome(run(fname, &case["args"], Some(&mut c)));
            (got, Some(common::dump(&c)))
        } else {
            (common::outcome(run(fname, &case["args"], None)), None)
        };
        if got != case["expect"] {
            failures.push(format!("{name}: expected {}, got {got}", case["expect"]));
            continue;
        }
        if let Some((records, events)) = state {
            if records != case["after"] {
                failures.push(format!("{name}: records differ: {records}"));
            }
            if events != case["events"] {
                failures.push(format!("{name}: events differ: {events}"));
            }
        }
    }
    assert!(
        failures.is_empty(),
        "{} of {} vectors differ:\n{}",
        failures.len(),
        cases.len(),
        failures.join("\n")
    );
}
