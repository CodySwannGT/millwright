//! `millwright quality-gate ROOT`: check Millwright's committed source with the installed Python
//! and JS parsers. A port of `scripts/quality_gate.py` (#234 step 6), which now only runs this
//! command. It reads the commit at `HEAD` of ROOT, proves each pack on its shipped contrasts, runs
//! the Python and React packs and the guidance-facts drift scan, and prints the report as the
//! script did (`json.dumps(..., indent=2)`). Exit 1 on drift, an error finding, a private path or
//! link in the commit, or a failed check; the script's tracebacks become one line naming the
//! failure.

use crate::argparse::{Arg, Kind, Parsed, Parser};
use mw_engine::ops::{guidance_facts, quality_git, quality_packs};
use mw_engine::py;
use serde_json::{Map, Value, json};
use std::collections::BTreeMap;
use std::io::Write;
use std::path::Path;

fn parser() -> Parser {
    Parser {
        prog: "millwright quality-gate",
        description: "Check Millwright's committed source using the installed Python and JS parsers.",
        args: vec![Arg {
            dest: "root",
            flag: "",
            metavar: "root",
            kind: Kind::Text,
            required: true,
            help: "path to the Millwright checkout",
        }],
        exclusive: &[],
    }
}

/// `SystemExit(message)` or an uncaught exception: the message on standard error, exit 1.
fn fail(message: &str) -> i32 {
    let _ = writeln!(std::io::stderr(), "{message}");
    1
}

/// Run `millwright quality-gate ARGS` from the installation at `install`: the exit status.
pub fn main(install: &Path, argv: &[String]) -> i32 {
    let p = parser();
    let v = match p.parse(argv) {
        Ok(Parsed::Help(h)) => {
            print!("{h}");
            return 0;
        }
        Ok(Parsed::Values(v)) => v,
        Err(_) => {
            return crate::evidence::usage_error(&p, "the arguments are invalid; see --help");
        }
    };
    let root = crate::session::pure_path(&Parsed::text(&v, "root").unwrap_or_default());
    match gate(install, &root) {
        Ok(code) => code,
        Err(e) => fail(&format!("quality gate error: {} {}", e.code, e.message)),
    }
}

fn gate(install: &Path, root: &str) -> Result<i32, mw_store::Error> {
    let (revision, files, skipped) = quality_git::snapshot(root, "HEAD", None, None)?;
    if !skipped.is_empty() {
        return Ok(fail("unexpected private path or link in Millwright"));
    }
    let inputs: BTreeMap<String, Vec<u8>> = files.iter().cloned().collect();
    let mut packs = Map::new();
    for name in ["python", "react"] {
        let proof = quality_packs::prove(install, &json!(name))?;
        let findings = quality_packs::run(install, &json!(name), &inputs)?;
        let controls = proof["cases"].as_array().map_or(0, Vec::len);
        packs.insert(
            name.into(),
            json!({"tool": proof["tool"], "controls": controls, "findings": findings}),
        );
    }
    // `b.decode("utf-8")` for every committed file.
    let mut texts = Map::new();
    for (path, bytes) in &files {
        let Ok(text) = std::str::from_utf8(bytes) else {
            return Ok(fail(&format!("UnicodeDecodeError: {path} is not UTF-8")));
        };
        texts.insert(path.clone(), Value::String(text.into()));
    }
    let mut documentation = Map::new();
    let drift = guidance_facts::scan(&texts, &mut documentation);
    let errors = packs.values().any(|p| {
        p["findings"]
            .as_array()
            .is_some_and(|f| f.iter().any(|f| f["severity"] == "error"))
    });
    let report = json!({
        "revision": revision,
        "packs": packs,
        "documentation": documentation,
        "drift": drift,
    });
    let text = py::dumps(
        &report,
        &py::Dumps {
            indent: Some(2),
            ..py::Dumps::default()
        },
    );
    println!("{text}");
    if !drift.is_empty() {
        return Ok(fail("review documented source references"));
    }
    if errors {
        return Ok(fail("quality gate failed"));
    }
    Ok(0)
}
