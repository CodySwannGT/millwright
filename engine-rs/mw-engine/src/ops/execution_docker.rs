//! Port of `engine/execution_docker.py`: opt-in Docker decisions reuse the normal restricted
//! runner on one local daemon. Helper-only: `execution.dispatch` selects it by name.

use super::delivery_checks as checks;
use super::execution_firecracker::Guard;
use crate::py;
use mw_core::digest;
use mw_store::{Error, require, uid};
use serde_json::{Map, Value, json};
use std::path::Path;
use std::time::Instant;

/// `launch(kit, artifact, policy, argv, cwd, stdin, deadline, *, guard)`: run one command in a
/// fresh container on the controller's private Docker engine, then remove the container. Returns
/// the exit code, the log and the details recorded in the receipt.
#[allow(clippy::too_many_arguments)]
pub fn launch(
    kit: &Value,
    artifact: &Path,
    policy: &Value,
    argv: &Value,
    cwd: &Value,
    stdin: &[u8],
    deadline: Instant,
    guard: Option<Guard>,
) -> Result<(i64, String, Value), Error> {
    let endpoint = match checks::private_docker() {
        Ok(endpoint) => endpoint,
        Err(e) if py::raised(&e, "OSError") || py::raised(&e, "SubprocessError") => {
            return Err(Error::new(
                "executor_unavailable",
                "local Docker context unavailable",
            ));
        }
        Err(e) => return Err(e),
    };
    require(kit.is_null(), "execution_requirements", "")?;
    checks::docker_cli(Some(&endpoint))?;
    let name = format!("mw-{}", uid());
    let mut diagnostics = Map::new();
    // A shorter reborrow, so the guard and the diagnostics share one lifetime.
    let guard: Option<Guard> = match guard {
        Some(g) => Some(&mut *g),
        None => None,
    };
    let ran = checks::launch(
        artifact,
        policy,
        argv,
        cwd,
        checks::Launch {
            name: Some(name.clone()),
            stdin: stdin.to_vec(),
            endpoint: Some(endpoint.clone()),
            deadline: Some(deadline),
            guard,
            diagnostics: if stdin.is_empty() {
                None
            } else {
                Some(&mut diagnostics)
            },
            ..Default::default()
        },
    );
    // finally: remove the container, whose failure replaces any earlier one.
    checks::remove(&name, Some(&endpoint))?;
    let (rc, log) = ran?;
    let mut details = Map::new();
    details.insert(
        "engine".into(),
        json!(digest(&json!(endpoint)).map_err(|_| Error::raised("ValueError"))?),
    );
    if !diagnostics.is_empty() {
        details.insert("stderr".into(), Value::Object(diagnostics));
    }
    Ok((rc, log, Value::Object(details)))
}
