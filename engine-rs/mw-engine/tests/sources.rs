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
