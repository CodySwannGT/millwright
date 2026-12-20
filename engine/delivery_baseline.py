"""Observe the current source without issuing a candidate, dispatch or release proof."""

import tempfile
from pathlib import Path

import delivery
import delivery_cases
import delivery_checks as checks
from delivery_scope import selected_files
from core import digest, now, require, uid


def measure(c, args):
    require(c.role == "owner", "denied")
    project = c.need("project", args["project"])
    require(not project.get("gaps"), "missing_sources")
    pins = delivery.heads(project)
    policy = project["policy"]
    plan = delivery.inventory_controls(project, dict(delivery.plan(project), pins=pins, version_clients=[]))
    require(not plan["conflicts"], "control_conflict", str(plan["conflicts"][:3]))
    require(plan["commands"], "missing_check", "Register local checks first")
    report = dict(project=project["id"], revision=project["rev"], policy=digest(policy), pins=pins,
                  verifier=c.instance, inputs=digest(plan["inputs"]), image=plan["image"], start=now(),
                  scope="local checks only", controls=plan["controls"], tests=[], passed=False)
    c.unlock()
    try:
        files = delivery.source(project, pins)
        report.update(files=len(files), bytes=sum(len(body) for _, body in files.values()),
                      omitted=sorted(policy.get("omit_private", {})))
        findings = checks.scan(files, policy)["findings"]
        report.update(findings=findings[:40], finding_count=len(findings))
        if not findings:
            # The temporary input is kept out of backups and candidate proof caches.
            with tempfile.TemporaryDirectory(prefix=".baseline-") as directory:
                artifact = Path(directory) / "input.tar"
                previous = None
                for spec in plan["commands"]:
                    selection = selected_files(spec, plan, files)
                    key = tuple(spec.get("components") or pins)
                    if previous != key:
                        body = checks.tar(selection)
                        artifact.write_bytes(body)
                        identity = digest(body)
                        del body
                        previous = key
                    test = checks.test_command(artifact, policy, spec)
                    delivery_cases.pin(test, spec, plan, policy, selection)
                    test.pop("argv")
                    report["tests"].append(dict(test, artifact=identity))
    finally:
        c.lock()
    current = c.need("project", project["id"])
    require(current["rev"] == project["rev"] and delivery.heads(current) == pins, "superseded")
    for test in report["tests"]:
        test["log_ref"] = c.blob(test.pop("log").encode())
    report.update(end=now(), passed=not findings and all(t["state"] == "passed" for t in report["tests"]))
    return c.put("check_baseline", uid(), report)
