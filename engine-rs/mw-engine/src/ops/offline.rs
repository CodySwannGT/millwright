//! `engine/offline.py`: the trusted deterministic transformation tool behind the `offline`
//! provider. No source programs or hooks executed.
//!
//! Python runs it as its own process (`agents.py`: `python3 -IB engine/offline.py`, specification
//! on standard input). `main` is that program: it reads the specification, applies each patch with
//! `git apply` and writes the result line; the return value is the process exit code. A binary entry
//! point that runs it as a separate process lands with `agents.rs`.

use crate::py::json::loads;
use crate::py::{Dumps, dumps};
use serde_json::{Value, json};
use std::io::Write;
use std::process::{Command, Stdio};

/// The offline tool. Exit codes as Python's: 0 on success, 3 when a patch does not apply, 1 for an
/// uncaught exception (Python also prints a traceback to standard error).
pub fn main(stdin: &[u8], stdout: &mut dyn Write, stderr: &mut dyn Write) -> i32 {
    let fail = |stderr: &mut dyn Write, what: &str| {
        let _ = writeln!(stderr, "offline: {what}");
        1
    };
    let spec = match loads(stdin) {
        Ok(v) => v,
        Err(_) => return fail(stderr, "invalid specification"),
    };
    let patches = match spec.get("patches") {
        Some(Value::Object(m)) => m.clone(),
        Some(_) => return fail(stderr, "patches is not a dict"),
        None if spec.is_object() => return fail(stderr, "KeyError: 'patches'"),
        None => return fail(stderr, "specification is not a dict"),
    };
    for (repo, patch) in patches {
        if !crate::py::truthy(&patch) {
            continue;
        }
        let Value::String(patch) = patch else {
            return fail(stderr, "patch is not a string");
        };
        let child = Command::new("git")
            .args([
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "apply",
                "--whitespace=error",
                "-",
            ])
            .current_dir(&repo)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn();
        let mut child = match child {
            Ok(c) => c,
            Err(e) => return fail(stderr, &e.to_string()),
        };
        // Write the patch from another thread so a full output pipe cannot block it.
        let mut input = child.stdin.take();
        let data = patch.into_bytes();
        let writer = std::thread::spawn(move || {
            if let Some(i) = input.as_mut() {
                let _ = i.write_all(&data);
            }
        });
        let output = child.wait_with_output();
        let _ = writer.join();
        match output {
            Ok(o) if o.status.success() => {}
            Ok(_) => return 3,
            Err(e) => return fail(stderr, &e.to_string()),
        }
    }
    let result = json!({"outcome": "edited", "usage": {"input": 0, "output": 0, "cash": 0}, "model": "patch"});
    let _ = writeln!(stdout, "{}", dumps(&result, &Dumps::default()));
    0
}
