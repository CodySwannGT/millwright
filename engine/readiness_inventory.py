"""Index-time observations of repository guidance and possible access dependencies."""

import json
from pathlib import PurePosixPath
import re
import subprocess

import embedded as guides
import project_extend
import quality_inventory
from core import Error, digest, require

# Count lexical references only. Never capture names, defaults or matched lines.
_PATTERNS = {
    "environment": re.compile(
        rb"\b(?:(?:os\.environ|ENV)\s*(?:\[|\.(?:get|fetch)\s*\()|"
        rb"(?:process|import\.meta)\.env\s*[.\[]|"
        rb"(?:getenv|Getenv|LookupEnv|Deno\.env\.get|env::var|GetEnvironmentVariable)\s*\()"
        rb"|\$\{[A-Z_][A-Z0-9_]*[}:]"
    ),
    "ci_secret": re.compile(rb"\b(?:secrets\s*[.\[]|(?:secretKeyRef|secretRef|from_secret)\s*:)"),
}
_LIMITS = dict(files=2048, bytes=8 * 1024**2, file_bytes=256 * 1024, locations=64)


def platform_digest(root):
    inputs = ("skills/millwright/SKILL.md", "engine/embedded.py", "engine/readiness_inventory.py",
              "engine/quality_inventory.py", "engine/quality_git.py")
    return digest([guides.charter(root), [digest((root / path).read_bytes()) for path in inputs]])


def start(root):
    return dict(platform=platform_digest(root), repositories={}, references=[],
                coverage=dict(files=0, bytes=0, skipped=0, over_budget=0, omitted_locations=0))


def preview(root, path, revision, files):
    from knowledge import git

    # The text snapshot may omit links, preserved files and binary inputs.
    # A non-directory parent would also prevent the same plan in a checkout.
    parents = {str(p) for name in guides.PATHS for p in PurePosixPath(name).parents if p.parts}
    tree = git(path, "--no-replace-objects", "ls-tree", "-tz", revision, "--",
               *guides.PATHS, *sorted(parents), binary=True)
    for row in tree.split(b"\0")[:-1]:
        attrs, raw = row.split(b"\t", 1)
        name = raw.decode()
        if name in parents and attrs.startswith(b"040000 tree "):
            continue
        if name in guides.PATHS and name in files and len(files[name]) <= 1 << 20:
            try:
                files[name].decode("utf-8")
                continue
            except UnicodeDecodeError:
                pass
        if name in parents or name in guides.PATHS:
            return dict(state="conflict", reason="unreadable_guidance", drift="unknown")
    return guides.inspect(files, root)


def inspect(data, root, repo, path, revision, files, skipped):
    result = preview(root, path, revision, files)
    data["repositories"][repo] = dict(revision=revision, **result)
    data["coverage"]["skipped"] += len(skipped)


def observe(data, repo, path, raw):
    # Called for non-private text blobs in the existing deterministic index traversal.
    if not (quality_inventory._SOURCE.search(path) or path.split("/")[-1] in
            ("Dockerfile", "Makefile", "Jenkinsfile")):
        return
    stats = data["coverage"]
    if len(path) > 240 or not path.isprintable() or re.search(r"(?i)secret|password|credential|token", path):
        stats["skipped"] += 1
        return
    if (stats["files"] >= _LIMITS["files"] or len(raw) > _LIMITS["file_bytes"]
            or stats["bytes"] + len(raw) > _LIMITS["bytes"]):
        stats["over_budget"] += 1
        return
    stats["files"] += 1
    stats["bytes"] += len(raw)
    for kind, pattern in _PATTERNS.items():
        if kind == "ci_secret" and not path.lower().endswith((".yaml", ".yml", ".json", "jenkinsfile")):
            continue
        count = sum(1 for _ in pattern.finditer(raw))
        if count:
            if len(data["references"]) < _LIMITS["locations"]:
                data["references"].append(dict(repo=repo, path=path, kind=kind, count=count))
            else:
                stats["omitted_locations"] += 1


def _current(c, p, *, for_guidance=False):
    import delivery

    idx = c.get("index", p["id"], {})
    if not idx.get("readiness"):
        return "unknown", {}
    try:
        data = json.loads(c.read(idx["readiness"]))
        pins = {name: r["revision"] for name, r in data["repositories"].items()}
        if pins != idx["sources"] or pins != delivery.heads(p):
            return "stale", {}
        if data["platform"] != platform_digest(c.root):
            if not for_guidance or project_extend.unread(p) or not re.fullmatch(r"[0-9a-f]{64}", data["platform"]):
                return "stale", {}
            # An upgrade changed the renderer. Recheck only the fixed integration
            # paths on the indexed commits. Never refresh the saved inventory here.
            import quality_git
            data = dict(start(c.root), rechecked=True)
            limits = dict.fromkeys(guides.PATHS, 1 << 20)
            for name, revision in pins.items():
                path = p["mirrors"][name]
                _, files, skipped = quality_git.snapshot(path, revision, path_limits=limits,
                                                        preserved=p.get("preserved_assets", {}).get(name))
                inspect(data, c.root, name, path, revision, files, skipped)
            if pins != delivery.heads(p):
                return "stale", {}
    except (Error, OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return "unknown", {}
    return ("partial" if project_extend.unread(p) or not pins else "current"), data


def _summary(state, data):
    repos = data.get("repositories", {})
    states = {r["state"] for r in repos.values()}
    status = ("conflict" if "conflict" in states else "update" if "update" in states else
              "current" if states == {"current"} and state == "current" else "unknown")
    return dict(state=status, index=state, repositories=repos)


def discovery(c, p):
    require(c.role == "owner", "denied")
    state, data = _current(c, p)
    summary = _summary(state, data)
    coverage = data.get("coverage", {})
    if coverage.get("over_budget") or coverage.get("omitted_locations"):
        state = "partial"
    return dict(state=state, advisory=True, embedded=summary,
                pins={name: r["revision"] for name, r in summary["repositories"].items()},
                coverage=dict(coverage, unavailable=len(project_extend.unread(p)), limits=_LIMITS),
                references=data.get("references", []),
                limitations=["Selected committed code and configuration on indexed local mirrors only.",
                             "Lexical matches can include examples or miss dynamic use. Review with the owner.",
                             "No evidence of required permissions, configured credentials or working access."])


def upgrade_request(check):
    """Keep project authority and workflow separate from a proposed content check."""
    preview = check["evidence"]["proposal"]
    name = preview["repository"]
    verb = "Refresh" if preview["drift"] == "behind" else "Review"
    fields = dict(title=f"{verb} embedded guidance in {name}",
                  instructions=(f"Read mission.status for {name} at {preview['revision']}. "
                                f"Confirm binding {check['evidence']['binding']} before any edits. "
                                "If it changed, stop and review the new preview. " + check["next"]))
    if preview["drift"] == "behind":
        # Verify the entire postimage so a refresh cannot silently drop local rules.
        assertions = {}
        for path, sha in preview["after"].items():
            key = name + "/" + path
            assertions["Match the reviewed preview for " + key] = dict(path=key, sha256=sha, must_change=True)
        fields.update(acceptance=list(assertions), verification=assertions,
                      embedded_refresh=dict(repository=name, binding=check["evidence"]["binding"]))
    return fields


def _pending_readback(c, p, t, cand, proof):
    """Recognize the same pending install when its original reply was lost."""
    if (t.get("cause") != "deployment_uncertain" or t.get("attempt")
            or t.get("last_attempt") != cand["attempt"]):
        return False
    deployment = c.get("deployment", p["id"], {})
    rid = deployment.get("pending")
    if not rid:
        return False
    release = c.get("release", rid, {})
    manifest = release.get("manifest", {})
    return (release.get("state") == "installing" and "staging" in release["stages"]
            and not release.get("install_refusal") and release["project"] == p["id"]
            and digest(manifest) == rid and deployment["sequence"] == manifest.get("deployment")
            and manifest.get("ticket") == t["id"] and manifest.get("candidate") == cand["id"]
            and manifest.get("pins") == cand["pins"] and manifest.get("run") == proof["run"])


def _landed_refresh(c, p, t):
    """Recognize only the verified change whose landing advanced the mirror.

    Git updates the ref before rechecking the proof and completing the PR.
    The old preview must still guard admission, edits and initial verification.
    A deferred landing has its file assertions checked again on the combination.
    """
    import delivery
    import ticket_refinement

    cid = t.get("candidate")
    if not cid or t["state"] not in ("integrating", "staging", "integrated", "observing", "suspended"):
        return False
    pr = c.get("pr", cid)
    if not pr or pr["state"] not in ("landing", "landed") or not pr.get("verified_run"):
        return False
    cand = c.need("candidate", cid)
    proof = c.need("proof", cid)
    manifest = proof.get("manifest", {})
    name = t["embedded_refresh"]["repository"]
    if not (cand["ticket"] == pr["ticket"] == t["id"] == manifest.get("ticket")
            and cid == manifest.get("candidate") and cand["project"] == pr["project"] == p["id"]
            and set(cand["changed"]) == {name} and cand["pins"][name] != cand["bases"][name]
            and cand["pins"] == pr["pins"] == manifest.get("pins")
            and proof["passed"] and proof["run"] == pr["verified_run"]
            and manifest.get("acceptance") == ticket_refinement.fingerprint(t)):
        return False
    if t["state"] != "integrating" and pr["state"] != "landed":
        return False
    if t["state"] in ("integrating", "staging") and cand["attempt"] != t.get("attempt"):
        return False
    if t["state"] == "suspended" and not _pending_readback(c, p, t, cand, proof):
        return False
    try:
        current = delivery.heads(p)
        if t["state"] == "integrated" and name in current:
            # A later candidate may include this deferred landing. Require its
            # ancestry here and its full preservation checks in delivery.
            tip = cand["pins"][name]
            return delivery.git(p["mirrors"][name], "merge-base", tip, current[name]) == tip
        return current == cand["pins"]
    except (Error, OSError, subprocess.TimeoutExpired):
        return False


def refresh_problem(c, p, t):
    """Recheck an enrolled refresh on admission and verification, including after an upgrade."""
    target = t["embedded_refresh"]
    # Retiring monitoring closes pending proposals. Once the mirror advanced,
    # settlement belongs to the reviewed ticket. Its hold and authorization
    # still apply, including when it accompanies another delivery.
    if _landed_refresh(c, p, t):
        return None
    if not any(m["active"] and m["project"] == p["id"] and dict(kind="embedded") in m["needs"]
               for m in c.all("mission")):
        return "embedded_mission_inactive"
    # An identical preview can recur after the need was retired or resolved.
    # The new proposal is a separate episode with its own authorization.
    if not any(g["active"] and g.get("ticket") == t["id"] and g["project"] == p["id"]
               and g["action"]["kind"] == "embedded" for g in c.all("mission_gap")):
        return "embedded_proposal_closed"
    for check in embedded(c, p):
        review = check["evidence"].get("review")
        if not review or review["embedded_refresh"] != target:
            continue
        # A normal refinement may add criteria. It cannot discard any postimage
        # or silently extend a refresh to unrelated paths.
        required = review["verification"]
        if not required.keys() <= set(t["acceptance"]) or any(
                t.get("verification", {}).get(k) != v for k, v in required.items()):
            return "embedded_verification_changed"
        if t["scope"] and set(t["scope"]) != {v["path"] for v in required.values()}:
            return "embedded_scope_changed"
        return None
    return "stale_embedded_preview"


def embedded(c, p):
    state, index = _current(c, p, for_guidance=True)
    evidence = _summary(state, index)
    if index.get("rechecked"):
        evidence.update(index="stale", source="pinned_preview")
    if state != "current":
        return [dict(state="unknown", reason="embedded_unknown", owner="agent",
                     next="Resolve missing mirrors and refresh the project index.", evidence=evidence)]
    # A mission can cover several mirrors. Keep installation, upgrades and
    # conflicting edits separate so no proposal can silently expand its remit.
    checks = []
    for name, repo in sorted(evidence["repositories"].items()):
        if repo["state"] == "current":
            continue
        drift = repo["drift"]
        status, action = {
            "behind": ("partial", "On the pinned checkout, compare embed plan with the reviewed paths and "
                       "hashes. Only after authorization run embed apply --expected with that fresh plan. "
                       "Preserve local text. Verify a clean second plan and submit the diff for normal review."),
            "customized": ("blocked", "Review the local change with its owner. Move local rules outside the "
                           "managed block or file through review. Never overwrite or auto-resolve the change."),
            "unmanaged": ("partial", "Review whether to adopt the integration. No refresh is authorized."),
            "unknown": ("blocked", "Inspect the receipt, missing paths and changes in ownership before planning."),
        }[drift]
        proposal = dict(repository=name, platform=index["platform"], **repo)
        checks.append(dict(state=status, owner="agent", reason="embedded_" + drift, next=action,
                           evidence=dict(evidence, state=repo["state"], repositories={name: repo},
                                         proposal=proposal, binding=digest(proposal))))
        if drift == "behind":
            request = upgrade_request(checks[-1])
            checks[-1]["evidence"]["review"] = {k: v for k, v in request.items() if k != "title"}
    return checks or [dict(state="ready", reason="embedded_current", next="", owner="none", evidence=evidence)]
