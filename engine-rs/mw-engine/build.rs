//! The landing stage this build serves (engine-rs/LANDING.md): which groups of engine-rs/landing.json
//! are switched on. `engine-rs/stage` names the last group on; `MW_LANDING_STAGE` overrides it, so
//! Checks can build and test every stage of the series from one commit.

use serde_json::Value;
use std::fmt::Write as _;
use std::path::Path;

fn main() {
    let here = Path::new(env!("CARGO_MANIFEST_DIR"));
    let landing = here.join("../landing.json");
    let stage_file = here.join("../stage");
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed={}", landing.display());
    println!("cargo:rerun-if-changed={}", stage_file.display());
    println!("cargo:rerun-if-env-changed=MW_LANDING_STAGE");
    let text = std::fs::read_to_string(&landing).expect("engine-rs/landing.json");
    let plan: Value = serde_json::from_str(&text).expect("engine-rs/landing.json is JSON");
    let groups = plan["groups"].as_array().expect("landing.json has groups");
    let names: Vec<&str> = groups
        .iter()
        .map(|g| g["name"].as_str().expect("a group has a name"))
        .collect();
    let chosen = match std::env::var("MW_LANDING_STAGE") {
        Ok(v) if !v.is_empty() => v,
        _ => std::fs::read_to_string(&stage_file)
            .expect("engine-rs/stage")
            .trim()
            .to_string(),
    };
    let stage = names
        .iter()
        .position(|n| *n == chosen)
        .unwrap_or_else(|| panic!("stage {chosen:?} is not a group of engine-rs/landing.json"));
    let mut out = String::new();
    let _ = writeln!(
        out,
        "/// The groups of engine-rs/landing.json, in the order they go live."
    );
    let _ = writeln!(out, "pub const GROUPS: &[&str] = &{names:?};");
    let _ = writeln!(out, "/// The last group this build switches on.");
    let _ = writeln!(out, "pub const STAGE: usize = {stage};");
    let mut modules = Vec::new();
    let mut entries = Vec::new();
    for (n, g) in groups.iter().enumerate() {
        for m in g["modules"].as_array().into_iter().flatten() {
            modules.push((m.as_str().expect("a module name").to_string(), n));
        }
        for e in g["entries"].as_array().into_iter().flatten() {
            entries.push((e.as_str().expect("an entry name").to_string(), n));
        }
    }
    let _ = writeln!(
        out,
        "/// Each engine module and the group it goes live with."
    );
    let _ = writeln!(out, "pub const MODULES: &[(&str, usize)] = &{modules:?};");
    let _ = writeln!(
        out,
        "/// Each Rust entry point outside `dispatch` and the group it goes live with."
    );
    let _ = writeln!(out, "pub const ENTRIES: &[(&str, usize)] = &{entries:?};");
    let dest = Path::new(&std::env::var("OUT_DIR").expect("OUT_DIR")).join("stage.rs");
    std::fs::write(dest, out).expect("write stage.rs");
}
