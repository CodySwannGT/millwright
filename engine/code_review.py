"""Owner-bound code review for agent changes, independent of test success and PR publication."""
from pathlib import PurePosixPath

import capabilities
import delivery_checks
import delivery_inputs
from core import Error, digest, require, safe
from operations import CODE_REVIEW as OPS
from review_protocol import EFFORTS, OPERATION, packet, validate


def policy(settings):
    if "code_review" not in settings:
        return None
    rule = settings["code_review"]
    error = "invalid_code_review_policy"
    require(isinstance(rule, dict) and set(rule) == {"providers", "effort"}
            and rule["effort"] in EFFORTS and isinstance(rule["providers"], list)
            and 1 <= len(rule["providers"]) <= 16, error)
    providers = rule["providers"]
    require(all(isinstance(k, str) and safe(k) for k in providers)
            and len(set(providers)) == len(providers), error)
    # Older controllers must see a missing required executor and refuse the candidate.
    required = settings.get("required")
    require(isinstance(required, list) and required.count(OPERATION) == 1
            and not any(cmd["id"] == OPERATION for field in ("checks", "remote_checks")
                        for cmd in settings.get(field, [])), error)
    return rule


def binding(c, project):
    for provider in policy(project["policy"])["providers"]:
        key = capabilities.key(project["id"], OPERATION, provider)
        item = c.get("capability", key)
        if item and item["source"]["kind"] == "gateway":
            return item
    return None


def text(content):
    require(b"\0" not in content and not delivery_checks.SECRET.search(content), "unsupported_review_input")
    try:
        return content.decode("utf-8")
    except UnicodeError as e:
        raise Error("unsupported_review_input") from e


def material(project, bases, pins, changed):
    """Read from immutable objects. Use the source reader's exclusions for both sides."""
    from delivery import git

    paths = {repo + "/" + name for repo, names in changed.items() for name in names}
    require(0 < len(paths) <= 256, "review_size_limit")
    rules = set()
    for path in paths:
        require(path.isprintable() and not delivery_checks.PRIVATE.search(path), "unsupported_review_input")
        for parent in PurePosixPath(path).parents:
            if parent.parts:
                rules.update(str(parent / name) for name in ("AGENTS.md", "CLAUDE.md"))
    before = delivery_inputs.source(project, bases, git, include=paths | rules)
    after = delivery_inputs.source(project, pins, git, include=paths)
    require(sum(len(raw) for _, raw in [*before.values(), *after.values()]) <= 8 << 20, "review_size_limit")
    for _, raw in [*before.values(), *after.values()]:
        text(raw)
    diffs = {}
    for repo, root in project["mirrors"].items():
        if bases[repo] == pins[repo]:
            require(repo not in changed, "review_scope")
            continue
        args = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color")
        observed = git(root, *args, "--name-only", "-z", bases[repo], pins[repo], "--", binary=True)
        require(observed.endswith(b"\0"), "review_scope")
        names = [text(name) for name in observed.split(b"\0")[:-1]]
        # No invisible intermediate-only paths or non-reviewable changes.
        require(names and sorted(names) == sorted(changed.get(repo, [])), "review_scope")
        for name in names:
            path = repo + "/" + name
            require(path in before or path in after, "review_scope")
            raw = git(root, *args, "--text", "--full-index", bases[repo], pins[repo], "--",
                      ":(literal)" + name, binary=True)
            require(raw, "review_scope")
            diffs[path] = text(raw)
    require(set(diffs) == paths, "review_scope")
    return {key: text(before[key][1]) for key in sorted(rules & before.keys())}, diffs


def request(c, project, cand, selected):
    scope = dict(purpose="millwright-code-review-v1", instance=c.instance, project=project["id"],
                 ticket=cand["ticket"], attempt=cand["attempt"], candidate=cand["id"],
                 bases=cand["bases"], pins=cand["pins"], policy=digest(project["policy"]),
                 binding=selected["nonce"], subject=selected["source"]["subject"],
                 provider=selected["environment"], effort=project["policy"]["code_review"]["effort"])
    return packet(scope, *material(project, cand["bases"], cand["pins"], cand["changed"]))


def status(c, project, cand):
    if not cand["changed"] or not policy(project["policy"]):
        return None
    if rejection := c.get("review_rejection", cand["id"]):
        # Replacing an unavailable provider must never wash away a received finding.
        return rejection["decision"]
    selected = binding(c, project)
    if not selected:
        return dict(state="unavailable", candidate=cand["id"])
    bundle = request(c, project, cand, selected)
    info = dict(candidate=cand["id"], provider=selected["environment"], request=bundle["request"],
                effort=bundle["scope"]["effort"], binding=selected["nonce"])
    row = c.get("code_review", bundle["request"])
    if not row:
        return dict(info, state="waiting")
    validate(bundle, row["data"])
    capabilities.verify_signature(selected, row["data"], row["signature"])
    return dict(info, state=row["data"]["verdict"], receipt=row["id"], evidence=digest(row["data"]))


def gate(c, project, cand):
    result = status(c, project, cand)
    if result is None:
        return {}
    require(result["state"] == "approved", "code_review_required", result["state"])
    return dict(code_review=result)


def confirm(c, project, pr):
    """Between component updates the writer lock can admit a policy or gateway change."""
    fresh = c.need("project", project["id"])
    if "code_review" in pr or "code_review" in fresh["policy"]:
        require(fresh["rev"] == project["rev"] and "code_review" in pr, "review_changed")
        selected = binding(c, fresh)
        require(selected and selected["nonce"] == pr["code_review"]["binding"], "review_changed")


def handle(c, op, a):
    import delivery

    require(c.role == c.actor == "owner", "denied")
    fields = {"candidate", "data", "signature"} if op == "review.record" else {"candidate"}
    require(set(a) == fields, "invalid_code_review")
    cand = c.need("candidate", safe(a["candidate"]))
    t = delivery.guard(c, cand["ticket"], cand["attempt"])
    project = c.need("project", t["project"])
    require(cand["project"] == project["id"] and cand["changed"] and policy(project["policy"]),
            "review_not_configured")
    delivery.validate_source(c, cand, t, project)
    if op == "review.status":
        return status(c, project, cand)
    if rejection := c.get("review_rejection", cand["id"]):
        prior = c.need("code_review", rejection["decision"]["receipt"])
        require(op == "review.record" and prior["data"] == a["data"] and prior["signature"] == a["signature"],
                "review_conflict")
        return prior
    selected = binding(c, project)
    require(selected, "review_unavailable")
    bundle = request(c, project, cand, selected)
    if op == "review.request":
        return bundle
    require(op == "review.record", "unknown_operation")
    data = a["data"]
    validate(bundle, data)
    capabilities.verify_signature(selected, data, a["signature"])
    prior = c.get("code_review", bundle["request"])
    if prior:
        require(prior["data"] == data, "review_conflict")
        return prior
    row = c.put("code_review", bundle["request"], dict(project=project["id"], candidate=cand["id"],
                scope=bundle["scope"], data=data, signature=a["signature"]), 0)
    if data["verdict"] == "changes_requested":
        c.put("review_rejection", cand["id"], dict(decision=status(c, project, cand)), 0)
    return row
