"""Opt-in Docker decisions reuse the normal restricted runner on one local daemon."""
import subprocess

import delivery_checks as checks
from core import Error, digest, require, uid


def launch(kit, artifact, policy, argv, cwd, stdin, deadline, *, guard):
    try:
        endpoint = checks.private_docker()
    except (OSError, subprocess.SubprocessError) as exc:
        raise Error("executor_unavailable", "local Docker context unavailable") from exc
    require(kit is None, "execution_requirements")
    checks.docker_cli(endpoint)
    name = "mw-" + uid()
    diagnostics = {} if stdin else None
    try:
        rc, log = checks.launch(artifact, policy, argv, cwd, name=name, stdin=stdin,
                                endpoint=endpoint, deadline=deadline, guard=guard, diagnostics=diagnostics)
    finally:
        checks.remove(name, endpoint=endpoint)
    details = dict(engine=digest(endpoint))
    if diagnostics:
        details["stderr"] = diagnostics
    return rc, log, details
