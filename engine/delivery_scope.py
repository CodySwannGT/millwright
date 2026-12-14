"""Optional hermetic component checks. Only an exact protected input can be reused."""
import time

import delivery_checks as checks
from core import canonical, digest, require


def authorize(c, run, files, policy, fresh):
    """Prepare a separate archive per explicit input boundary. Everything else gets the full tree."""
    planned = []
    plan = run["plan"]
    for check in plan["commands"]:
        components = check.get("components")
        if components is None:
            planned.append((check, run["manifest"]["artifact"], None, None))
            continue
        require(isinstance(components, list) and components and all(
            isinstance(name, str) and name in plan["pins"] for name in components
        ) and (check.get("cwd", ".") in (".", *components)), "invalid_components")
        subset = {k: v for k, v in files.items() if k.partition("/")[0] in components}
        artifact = c.blob(checks.tar(subset))
        run["evidence"].append(artifact)
        # No ambient workspace, controller credentials, outside dependencies or
        # network. A worker cannot submit its own cache record.
        signature = digest([c.instance, run["project"], artifact, check, policy, plan["image"],
                            plan["inputs"], plan["python"], plan.get("runtime"), plan["controls"]])
        hit = None if fresh else c.get("check_result", signature)
        if hit:
            proof = c.need("verification", hit["run"])
            require(proof["passed"] and proof["verifier"] == c.instance
                    and artifact in proof["evidence"] and hit["proof"] in proof["evidence"],
                    "untrusted_cache")
            import json
            result = json.loads(c.read(hit["proof"]))
            require(result["input"] == signature and result["state"] == "passed"
                    and result["artifact"] == artifact and result["rule"] == check["id"],
                    "untrusted_cache")
            c.read(artifact)
            hit = dict(result, cached=True, reused_from=proof["id"], elapsed=0.0)
        planned.append((check, artifact, signature, hit))
    return planned


def execute(c, run, policy, planned):
    for check, archive, signature, hit in planned:
        if hit is not None:
            run["tests"].append(hit)
            continue
        result = checks.test_command(c.home / "artifacts" / archive, policy, check)
        if signature:
            result.update(input=signature, cached=False, artifact=archive)
        run["tests"].append(result)


def retain(c, run):
    if not run["passed"]:
        return
    for record in run.get("tests", []):
        if record.get("input") and not record.get("cached"):
            proof = c.blob(canonical(record).encode())
            run["evidence"].append(proof)
            c.put("check_result", record["input"], dict(run=run["run"], project=run["project"],
                                                        proof=proof, at=int(time.time())))
