"""Optional hermetic component checks. Only an exact protected input can be reused."""
import time
import tempfile
from contextlib import ExitStack
from pathlib import Path

import delivery_cases
import delivery_checks as checks
import reach
from core import Error, canonical, digest, require


def selected_files(check, plan, files):
    components = check.get("components")
    if components is None:
        return files
    require(isinstance(components, list) and components and all(
        isinstance(name, str) and name in plan["pins"] for name in components
    ) and (check.get("cwd", ".") in (".", *components)), "invalid_components")
    return {k: v for k, v in files.items() if k.partition("/")[0] in components}


def authorize(c, run, files, policy, fresh, sources):
    """Prepare a separate archive per explicit input boundary. Everything else gets the full tree."""
    planned = []
    plan = run["plan"]
    # A cached success cannot show the transition requested by this criterion.
    compare_now = {row["link"]["check"] for row in plan["acceptance"]["criteria"]
                   if row.get("must_change") and "link" in row}
    for check in plan["commands"]:
        components = check.get("components")
        compare = "compare_paths" in check
        if components is None:
            planned.append((check, None if compare else run["manifest"]["artifact"], None, None))
            continue
        subset = selected_files(check, plan, sources if compare else files)
        artifact = c.blob(checks.tar(subset))
        run["evidence"].append(artifact)
        run.setdefault("private_evidence", []).append(artifact)
        # No ambient workspace, controller credentials, outside dependencies or
        # network. A worker cannot submit its own cache record.
        signature = digest([c.instance, run["project"], artifact, check, policy, plan["image"],
                            plan["inputs"], plan["python"], plan.get("runtime"), plan["controls"], plan["drivers"],
                            {k: v for k, v in plan.get("execution", {}).items() if k not in ("ticket", "ticket_version")}])
        hit = None if fresh or check["id"] in compare_now else c.get("check_result", signature)
        if hit:
            proof = c.need("verification", hit["run"])
            require(proof["passed"] and proof["verifier"] == c.instance
                    and artifact in proof["evidence"] and hit["proof"] in proof["evidence"],
                    "untrusted_cache")
            import json
            result = json.loads(c.read(hit["proof"]))
            require(result["input"] == signature and result["state"] == "passed"
                    and result["artifact"] == artifact and result["rule"] == check["id"]
                    and result.get("log_ref") in proof["evidence"], "untrusted_cache")
            c.read(artifact)
            try:
                c.read(result["log_ref"])
            except OSError:
                raise Error("evidence_unavailable") from None
            hit = dict(result, cached=True, reused_from=proof["id"], elapsed=0.0) if reach.trusted(c, [result]) else None
        planned.append((check, artifact, signature, hit))
    return planned


def execute(c, run, policy, planned, sources):
    # Share one disposable source-only input across opt-in full-tree checks.
    raw = None
    with ExitStack() as stack:
        for check, archive, signature, hit in planned:
            if hit is not None:
                run["tests"].append(hit)
                continue
            if archive is None and raw is None:
                directory = stack.enter_context(tempfile.TemporaryDirectory(prefix=".cases-"))
                raw = Path(directory) / "input.tar"
                raw.write_bytes(checks.tar(sources))
            path = raw if archive is None else c.home / "artifacts" / archive
            import execution
            result = execution.run(c, run["plan"], path, policy, check, place=run.get("place"))
            if "compare_paths" in check:
                delivery_cases.pin(result, check, run["plan"], policy, selected_files(check, run["plan"], sources))
            if signature:
                result.update(input=signature, cached=False, artifact=archive)
            run["tests"].append(result)


def retain(c, run):
    """Recheck evidence under the writer lock before publishing any cache pointers."""
    pending = []
    try:
        for test in run.get("tests", []):
            if test.get("cached"):
                c.read(test["log_ref"])
            else:
                log = test.pop("log")
                test["log_ref"] = c.blob(log.encode())
                if test["state"] != "passed":
                    test["detail"] = log[-800:]
            run["evidence"].append(test["log_ref"])
        if not run["passed"]:
            return
        for record in run.get("tests", []):
            if record.get("input") and not record.get("cached"):
                proof = c.blob(canonical(record).encode())
                run["evidence"].append(proof)
                run.setdefault("private_evidence", []).append(proof)
                pending.append((record["input"], proof))
    except (Error, OSError) as exc:
        if isinstance(exc, Error) and exc.code not in ("artifact_corrupt", "missing_artifact"):
            raise
        # The running proof was committed before execution. Leave an unusable
        # receipt, release the slot and keep unsealed output out of the journal.
        for test in run.get("tests", []):
            test.pop("log", None)
            if test.get("log_ref") not in run["evidence"]:
                test.pop("log_ref", None)
                test["state"] = "unavailable"
        run.update(state="unavailable", passed=False, reason=getattr(exc, "code", "evidence_unavailable"),
                   message="Verification evidence unavailable. Restore storage and run a fresh check.")
        return
    for signature, proof in pending:
        c.put("check_result", signature, dict(run=run["run"], project=run["project"],
                                             proof=proof, at=int(time.time())))


# Run in the same networkless, read-only executor as other protected checks.
# Verify actual packaged paths, not just the proposed task description.
DOCUMENTS = r"""
import json, pathlib, sys, xml.etree.ElementTree as ET
paths = json.loads(sys.argv[1])
assert paths
for name in paths:
    path = pathlib.Path(name)
    assert path.is_file() and not (path.stat().st_mode & 0o111)
    text = path.read_text(encoding="utf-8")
    assert text.strip() and "\0" not in text
    if path.suffix.lower() == ".svg":
        assert "<!DOCTYPE" not in text.upper()
        root = ET.fromstring(text)
        assert root.tag in ("svg", "{http://www.w3.org/2000/svg}svg")
        for node in root.iter():
            assert node.tag.split("}")[-1].lower() not in ("script", "foreignobject")
            assert all(not key.lower().startswith("on") for key in node.attrib)
    else:
        assert path.suffix.lower() in (".txt", ".md", ".rst")
print("packaged document integrity")
"""


def check_documents(spec, ticket, candidate):
    import intent

    if not intent.document_scope(ticket["scope"]):
        return
    changed = sorted(repo + "/" + name for repo, paths in candidate.get("changed", {}).items()
                     for name in paths)
    require(not any(item["id"] == "millwright.document" for item in spec["commands"] + spec["remote"]),
            "control_conflict")
    spec["commands"].append(dict(id="millwright.document", cases=["packaged document integrity"],
                                 compatibility=False, argv=["python3", "-ISc", DOCUMENTS, canonical(changed)]))
