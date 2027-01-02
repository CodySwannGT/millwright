//! Every Rust port names the Python source it was translated from (engine-rs/ported.json). When
//! that source changes, for example a fix merged on main, this fails until the change is ported
//! and the file re-pinned with `python3 -I -B engine-rs/tools/pin-sources.py --update engine/NAME.py`.
use std::process::Command;

#[test]
fn every_port_matches_its_pinned_python_source() {
    let root = concat!(env!("CARGO_MANIFEST_DIR"), "/../..");
    let out = Command::new("python3")
        .args(["-I", "-B"])
        .arg(format!("{root}/engine-rs/tools/pin-sources.py"))
        .output()
        .expect("python3");
    assert!(
        out.status.success(),
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
}

/// Each routed module (`mw_engine::ROUTED`) has an entry in engine-rs/routed.json naming its
/// change, and each entry a module that Rust routes.
#[test]
fn routed_modules_match_routed_json() {
    let root = concat!(env!("CARGO_MANIFEST_DIR"), "/../..");
    let text =
        std::fs::read_to_string(format!("{root}/engine-rs/routed.json")).expect("routed.json");
    let json: serde_json::Value = serde_json::from_str(&text).expect("routed.json is JSON");
    let mut listed: Vec<String> = json
        .as_object()
        .expect("an object")
        .keys()
        .map(|k| {
            k.trim_start_matches("engine/")
                .trim_end_matches(".py")
                .to_string()
        })
        .collect();
    listed.sort();
    let mut routed: Vec<String> = mw_engine::ROUTED.iter().map(|m| m.to_string()).collect();
    routed.sort();
    assert_eq!(routed, listed);
}
