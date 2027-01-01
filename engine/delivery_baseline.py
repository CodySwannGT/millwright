"""Observe the current source without issuing a candidate, dispatch or release proof."""

import tempfile
from pathlib import Path

import delivery
import delivery_cases
import delivery_inputs
import execution
import delivery_checks as checks
from delivery_scope import selected_files
import project_extend
from core import Error, digest, now, require, uid


def resolve(project, pins):
    return delivery.inventory_controls(project, dict(delivery.plan(project), pins=pins, version_clients=[]))


def observations(c, project, pins):
    from publication import observed_base

    seen = {}
    for repo, base in pins.items():
        try:
            seen[repo] = observed_base(c, project, repo, base)
        except Error as e:
            if e.code != "untracked_commit":
                raise
            # Local measurements remain useful without a verified upstream.
    return seen


def checked(c, project, pins, baseline):
    """Read a complete independent measurement for these sources and this verifier."""
    require(isinstance(baseline, str), "upstream_baseline")
    report = c.get("check_baseline", baseline, {})
    plan = execution.attach(c, resolve(project, pins), project)
    require(pins == delivery.heads(project) == report.get("pins")
            and report.get("execution") == plan.get("execution")
            and report.get("project") == project["id"] and report.get("revision") == project["rev"]
            and report.get("policy") == digest(project["policy"])
            and report.get("verifier") == c.instance and report.get("passed") is True
            and report.get("stops", report.get("finding_count")) == 0 and plan["commands"]
            and not (plan["conflicts"] or plan["remote"] or plan["browser"])
            and report["inputs"] == digest(plan["inputs"]) and report["image"] == plan["image"]
            and report["controls"] == plan["controls"]
            and report.get("preserved_assets") == plan.get("preserved_assets")
            and [t["rule"] for t in report["tests"]] == [spec["id"] for spec in plan["commands"]]
            and report.get("observations") == observations(c, project, pins), "upstream_baseline")
    for test in report["tests"]:
        require(test["state"] == "passed" and test["rc"] == 0 and not test["missing"], "upstream_baseline")
        c.read(test["log_ref"])
    return report


def for_merge(c, project, candidate, manifest, remote, baseline):
    """Accept a measured upstream for one protected PR. No release or landing authority."""
    import publication

    pins = candidate["bases"]
    history = manifest["reconciliation"].get("upstream", {})
    report = checked(c, project, pins, baseline)
    seen = report["observations"]
    repo = remote["repo"]
    require((history or report.get("preserved_assets")) and set(candidate["changed"]) == {repo}
            and report["policy"] == manifest["policy"]
            and report.get("preserved_assets") == manifest.get("preserved_assets")
            and seen.get(repo, {}).get("remote") == remote["id"]
            and all(name in seen and all(entry[k] == v for k, v in seen[name].items())
                    for name, entry in history.items()), "upstream_baseline")
    # The primary branch is checked through GitHub as well. Verify the other observed components too.
    publication.check_bases(c, remote, project["branch"], candidate, seen)
    return dict(baseline=baseline, measurement=digest(report), pins=pins, policy=manifest["policy"],
                previous=manifest["previous"], history=history)


def confirm_heads(c, review):
    import publication

    for seen in review["sources"].values():
        remote = c.need("git_remote", seen["remote"])
        require(publication.head(c, remote, seen["ref"]) == seen["pin"], "stale_base")


def broken(project, before, pins):
    """What cannot work in the files that changed since these earlier revisions, and was not that way before."""
    paths = set()
    for repo, path in project["mirrors"].items():
        names = delivery.git(path, "diff", "--no-renames", "--name-only", "-z", before[repo], pins[repo], "--", binary=True)
        paths |= {repo + "/" + delivery_inputs.path_text(name) for name in names.split(b"\0") if name}
    policy = project["policy"]
    files = delivery_inputs.source(project, pins, delivery.git, include=paths)
    found = [f for f in checks.scan(files, policy)["findings"] if f["rule"] in checks.BROKEN]
    there = delivery_inputs.earlier(project, before, delivery.git, {f["path"] for f in found})
    return checks.stops(files, found, there, checks.scan(there, policy)["findings"], policy)


def archive(c, project, baseline, accept=()):
    """Bind a source-only archive to the previous release and the observed Git range.

    Nobody checked these commits. A leftover merge mark or a file that cannot be read stops them, unless the owner names it.
    """
    policy = project["policy"]
    require(not project.get("preserved_assets") and "remote_target" not in policy
            and not any(policy.get(k) for k in ("product", "remote_checks", "destinations")),
            "local_archive_only")
    pins = delivery.heads(project)
    report = checked(c, project, pins, baseline)
    sources = report["observations"]
    require(sources.keys() == pins.keys(), "untracked_commit")
    deployment = c.get("deployment", project["id"], {})
    previous = deployment.get("active")
    prior, _ = delivery.since(c, project, previous)
    require(prior.keys() == pins.keys(), "stale_base")
    commits = {}
    for repo, path in project["mirrors"].items():
        base, tip = prior[repo], pins[repo]
        require(delivery.git(path, "merge-base", base, tip) == base, "nonlinear_release", repo)
        commits[repo] = sorted(delivery.git(path, "rev-list", base + ".." + tip).splitlines())
    wrong = broken(project, prior, pins)
    accept = sorted(accept)
    open_ = [f for f in wrong if f["path"] not in accept]
    require(not open_, "broken_source", "; ".join(f"{f['path']}:{f['line']} {f['observed']}" for f in open_[:5]))
    require(set(accept) == {f["path"] for f in wrong}, "nothing_to_accept")
    scope = dict(project=project["id"], revision=project["rev"], verifier=c.instance, target="local source archive",
                 policy=report["policy"], previous=previous, from_pins=prior, pins=pins, sources=sources,
                 measurement=digest(report), commits=commits, **(dict(accepted=wrong) if wrong else {}))
    return dict(scope, history=dict(baseline=baseline, approve=digest(scope), **(dict(accept=accept) if accept else {})))


def names(accept):
    require(isinstance(accept, list) and all(isinstance(name, str) for name in accept), "invalid_accept")
    return set(accept)


def approved_archive(c, project, history):
    require(isinstance(history, dict) and set(history) - {"accept"} == {"baseline", "approve"}, "history_changed")
    review = archive(c, project, history["baseline"], names(history.get("accept", [])))
    require(history == review["history"] and any(review["commits"].values()), "history_changed")
    return review


def execute(c, plan, policy, files, commands, pins):
    """Run registered commands on one source tree. The caller has released the writer."""
    tests = []
    # The temporary input is kept out of backups and candidate proof caches.
    with tempfile.TemporaryDirectory(prefix=".baseline-") as directory:
        artifact = Path(directory) / "input.tar"
        previous = None
        for spec in commands:
            selection = selected_files(spec, plan, files)
            key = tuple(spec.get("components") or pins)
            if previous != key:
                body = checks.tar(selection)
                artifact.write_bytes(body)
                identity = digest(body)
                del body
                previous = key
            test = execution.run(c, plan, artifact, policy, spec)
            delivery_cases.pin(test, spec, plan, policy, selection)
            test.pop("argv")
            tests.append(dict(test, artifact=identity))
    return tests


def run_at(c, project, pins, ids):
    """Run selected registered checks on explicit pins, such as a deployed release.

    Issues no candidate, proof, release or baseline. The current policy defines each check."""
    require(not project_extend.unread(project), "missing_sources")
    plan = execution.attach(c, resolve(project, pins), project)
    require(not plan["conflicts"], "control_conflict", str(plan["conflicts"][:3]))
    commands = [spec for spec in plan["commands"] if spec["id"] in ids]
    require(commands and len(commands) == len(set(ids)), "unknown_check")
    policy = project["policy"]
    c.unlock()
    try:
        tests = execute(c, plan, policy, delivery.source(project, pins), commands, pins)
    finally:
        c.lock()
    current = c.need("project", project["id"])
    require(current["rev"] == project["rev"] and execution.resolve(c, current) == plan.get("execution"), "superseded")
    for test in tests:
        test["log_ref"] = c.blob(test.pop("log").encode())
    return tests


def measure(c, args):
    require(c.role == "owner", "denied")
    project = c.need("project", args["project"])
    require(not project_extend.unread(project), "missing_sources")
    pins = delivery.heads(project)
    policy = project["policy"]
    plan = execution.attach(c, resolve(project, pins), project)
    require(not plan["conflicts"], "control_conflict", str(plan["conflicts"][:3]))
    require(plan["commands"], "missing_check", "Register local checks first")
    report = dict(project=project["id"], revision=project["rev"], policy=digest(policy), pins=pins,
                  verifier=c.instance, inputs=digest(plan["inputs"]), image=plan["image"], start=now(),
                  scope="local checks only", controls=plan["controls"], tests=[], passed=False)
    if "execution" in plan:
        report["execution"] = plan["execution"]
    report["observations"] = observations(c, project, pins)
    if "preserved_assets" in plan:
        report["preserved_assets"] = plan["preserved_assets"]
    c.unlock()
    try:
        files = delivery.source(project, pins)
        report.update(files=len(files), bytes=sum(len(body) for _, body in files.values()),
                      omitted=sorted(policy.get("omit_private", {})))
        findings = checks.scan(files, policy)["findings"]
        stops = checks.stops(files, findings, files, findings, policy)  # All of it was there before.
        report.update(findings=findings[:40], finding_count=len(findings), stops=len(stops))
        if not stops:
            report["tests"] = execute(c, plan, policy, files, plan["commands"], pins)
    finally:
        c.lock()
    current = c.need("project", project["id"])
    require(execution.resolve(c, current) == plan.get("execution"), "superseded")
    require(current["rev"] == project["rev"] and delivery.heads(current) == pins
            and observations(c, current, pins) == report["observations"], "superseded")
    for test in report["tests"]:
        test["log_ref"] = c.blob(test.pop("log").encode())
    report.update(end=now(), passed=not stops and all(t["state"] == "passed" for t in report["tests"]))
    return c.put("check_baseline", uid(), report)
