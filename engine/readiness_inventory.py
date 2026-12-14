"""Index-time observations of repository guidance and possible access dependencies."""

import json
import re
import subprocess

import embedded as guides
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


def _platform(root):
    inputs = ("skills/millwright/SKILL.md", "engine/embedded.py", "engine/readiness_inventory.py",
              "engine/quality_inventory.py", "engine/quality_git.py")
    return digest([guides.charter(root), [digest((root / path).read_bytes()) for path in inputs]])


def start(root):
    return dict(platform=_platform(root), repositories={}, references=[],
                coverage=dict(files=0, bytes=0, skipped=0, over_budget=0, omitted_locations=0))


def inspect(data, root, repo, path, revision, files, skipped):
    from knowledge import git

    # The text snapshot omits links and binary files. Check the small fixed set
    # of entry points too, including optional overrides. Match embed's byte limit.
    names = git(path, "--no-replace-objects", "ls-tree", "--name-only", "-z", revision, "--",
                *guides.PATHS).split("\0")
    if any(name and (name not in files or len(files[name]) > 1 << 20) for name in names):
        result = dict(state="conflict", reason="unreadable_guidance")
    else:
        result = guides.inspect(files, root)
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


def _current(c, p):
    import delivery

    idx = c.get("index", p["id"], {})
    if not idx.get("readiness"):
        return "unknown", {}
    try:
        data = json.loads(c.read(idx["readiness"]))
        pins = {name: r["revision"] for name, r in data["repositories"].items()}
        if data["platform"] != _platform(c.root) or pins != idx["sources"] or pins != delivery.heads(p):
            return "stale", {}
    except (Error, OSError, subprocess.TimeoutExpired, ValueError):
        return "unknown", {}
    return ("partial" if p["gaps"] or not pins else "current"), data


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
                coverage=dict(coverage, unavailable=len(p["gaps"]), limits=_LIMITS),
                references=data.get("references", []),
                limitations=["Selected committed code and configuration on indexed local mirrors only.",
                             "Lexical matches can include examples or miss dynamic use. Review with the owner.",
                             "No evidence of required permissions, configured credentials or working access."])


def embedded(c, p):
    evidence = _summary(*_current(c, p))
    state, owner, action = {
        "current": ("ready", "none", ""),
        "conflict": ("blocked", "agent", "Review conflicting managed guidance and verify with embed plan."),
        "update": ("partial", "agent", "Preview embed plan and propose repository guidance changes."),
        "unknown": ("unknown", "agent", "Resolve missing mirrors and refresh the project index."),
    }[evidence["state"]]
    return [dict(state=state, reason="embedded_" + evidence["state"], next=action, owner=owner, evidence=evidence)]
