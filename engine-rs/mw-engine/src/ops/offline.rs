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

#[cfg(test)]
mod tests {
    use super::*;

    fn run(spec: &str) -> (i32, String) {
        let (mut out, mut err) = (Vec::new(), Vec::new());
        let code = main(spec.as_bytes(), &mut out, &mut err);
        (code, String::from_utf8(out).unwrap())
    }

    #[test]
    fn applies_patches_like_python() {
        let dir = std::env::temp_dir().join(format!("mw-offline-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("a.txt"), "one\n").unwrap();
        let patch = "--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-one\n+two\n";
        let spec = json!({"patches": {dir.to_str().unwrap(): patch, "/nonexistent-empty": ""}});
        // Python's output line, byte for byte.
        let expected = "{\"outcome\": \"edited\", \"usage\": {\"input\": 0, \"output\": 0, \"cash\": 0}, \"model\": \"patch\"}\n";
        assert_eq!(run(&spec.to_string()), (0, expected.to_string()));
        assert_eq!(std::fs::read_to_string(dir.join("a.txt")).unwrap(), "two\n");
        // The same patch no longer applies.
        assert_eq!(run(&spec.to_string()).0, 3);
        assert_eq!(run("{}").0, 1);
        assert_eq!(run("[]").0, 1);
        assert_eq!(run("{\"patches\": {\"/nonexistent-dir\": \"x\"}}").0, 1);
        assert_eq!(run("{\"patches\": {}}"), (0, expected.to_string()));
        let _ = std::fs::remove_dir_all(&dir);
    }
}
