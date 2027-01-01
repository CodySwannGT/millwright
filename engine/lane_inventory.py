"""Adoption evidence for delivery lanes. Evidence can narrow a decision, never grant one."""
import re
from pathlib import Path

from core import Error, digest, require, safe
from knowledge import git
import project_extend

# Bound the amount of repository prose processed. Keep citations and branch names,
# never arbitrary workflow lines, command text, repository paths or commit messages.
MAX_BRANCHES = 200
MAX_FILES = 80
MAX_BYTES = 256 * 1024
WORKFLOWS = (".github/workflows", ".circleci", ".buildkite", ".gitlab/ci",
             ".gitlab-ci.yml", "azure-pipelines.yml", "Jenkinsfile", "bitbucket-pipelines.yml")
GUIDES = ("CONTRIBUTING.md", "CONTRIBUTING", ".github/CONTRIBUTING.md", "docs/CONTRIBUTING.md")
PRODUCTION = re.compile(r"\bprod(?:uction)?\b", re.I)
DEPLOY = re.compile(r"\b(?:deploy(?:ment)?s?|publish|release|environment)\b", re.I)
TRIGGERS = re.compile(r"^\s*(?:-\s*)?(?:branches(?:-ignore)?|only|except|if|filters|refs|branch)\s*:", re.I)
ENVIRONMENT = re.compile(r"^\s*environment\s*:", re.I)


def branch_name(value):
    """A Git branch may contain a slash. Project, ticket and repository IDs may not."""
    require(isinstance(value, str) and len(value) <= 200, "invalid_branch")
    for part in value.split("/"):
        safe(part)
        require(not part.endswith((".", ".lock")), "invalid_branch")
    return value


def _mentions(text, names):
    # Delimit the complete ref. Never mistake main-fix or team/main for main.
    words = re.findall(r"[A-Za-z0-9_./-]+", text.replace("refs/heads/", ""))
    return sorted(set(names).intersection(word.rstrip(".") for word in words))


def _push(name, lines, filters, branch):
    # A lone branch filter elsewhere in the file is not evidence of a push.
    # Only recognize a direct, unconditional GitHub push. Other dialects,
    # mixed events and expressions are reported for review, never guessed.
    if not (name.startswith(".github/workflows/") and name.endswith((".yml", ".yaml"))):
        return False
    if len(filters) != 1 or any("\t" in line or "${{" in line for line in lines):
        return False
    active = [line.rstrip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    events = [i for i, line in enumerate(active) if re.match(r"""^['"]?on['"]?\s*:""", line)]
    if len(events) != 1 or active[events[0]] not in ("on:", "'on':", '"on":'):
        return False
    start = events[0] + 1
    end = next((i for i in range(start, len(active)) if not active[i].startswith(" ")), len(active))
    if active[start:end] != ["  push:", "    " + filters[0].strip()]:
        return False
    if not any(line.strip() == "jobs:" for line in active):
        return False
    line = filters[0]
    # Recognize just the explicit one-line list. Globs, filters, exclusions and
    # expressions belong in review, even when a comment mentions the default.
    spec = re.fullmatch(r"""\s*branches\s*:\s*\[\s*(["']?)([A-Za-z0-9_./-]+)\1\s*\]\s*""", line)
    return bool(spec and spec[2] == branch)


def _deployment(lines):
    """Credit only a literal job, environment and action in the same block.

    This is positive evidence for a recommendation. Leave reusable workflows,
    expressions, inline mappings and unrecognized forms for the policy review.
    """
    active = [s.rstrip() for s in lines if s.strip() and not s.lstrip().startswith("#")]
    if active.count("jobs:") != 1:
        return False
    jobs = []
    for line in active[active.index("jobs:") + 1:]:
        if not line.startswith(" "):
            break
        if re.fullmatch(r"  [A-Za-z_][A-Za-z0-9_-]*:", line):
            jobs.append([line])
        elif not jobs or not line.startswith("    "):
            return False
        else:
            jobs[-1].append(line)
    found = False
    for name, *body in jobs:
        env = [s for s in body if ENVIRONMENT.match(s)]
        delivery = DEPLOY.search(name.replace("_", " "))
        if not delivery and not env:
            continue
        if not delivery:
            return False
        if len(env) != 1 or not re.fullmatch(r"""    environment: +(["']?)[A-Za-z0-9._/-]+\1""", env[0]):
            return False
        if body.count("    steps:") != 1:
            return False
        steps = body[body.index("    steps:") + 1:]
        if not steps or not re.fullmatch(r"      - (?:run|uses): +[^#\s].*", steps[0]):
            return False
        found = True
    return found


def _files(path, commit, names):
    raw = git(path, "ls-tree", "-rz", commit, "--", *WORKFLOWS, *GUIDES, binary=True)
    entries = [line.split(b"\t", 1) for line in raw.split(b"\0") if line]
    files, incomplete = [], len(entries) > MAX_FILES
    for header, filename in entries[:MAX_FILES]:
        mode, kind, oid = header.decode("ascii").split()
        try:
            name = filename.decode()
        except UnicodeDecodeError:
            # Replacement decoding can collapse two different workflow paths.
            files.append(dict(path=None, path_sha256=digest(filename), mode=mode, oid=oid,
                              kind="workflow", excluded="non_utf8_path"))
            incomplete = True
            continue
        guide = name in GUIDES
        row = dict(path=name, mode=mode, oid=oid, kind="guide" if guide else "workflow")
        files.append(row)
        if (kind != "blob" or mode not in ("100644", "100755") or
                int(git(path, "cat-file", "-s", oid)) > MAX_BYTES):
            incomplete = True
            continue
        data = git(path, "cat-file", "blob", oid, binary=True)
        if b"\0" in data:
            incomplete = True
            continue
        try:
            text = data.decode()
        except UnicodeDecodeError:
            row["excluded"] = "non_utf8_content"
            incomplete = True
            continue
        lines = text.splitlines()
        filters = [line for line in lines if TRIGGERS.search(line)]
        row.update(mentions=_mentions(text, names),
                   push=[n for n in names if not guide and _push(name, lines, filters, n)],
                   triggers=[i for i, line in enumerate(lines, 1) if TRIGGERS.search(line)][:24],
                   environments=[i for i, line in enumerate(lines, 1) if ENVIRONMENT.search(line)][:24],
                   deployment=not guide and bool(DEPLOY.search(text.replace("_", " "))),
                   declared=not guide and _deployment(lines),
                   production=bool(PRODUCTION.search(text.replace("_", " "))) or
                   any(re.fullmatch(r"""\s*environment:\s*["']?live["']?\s*""", s, re.I) for s in lines))
    return files, incomplete


def _rules(names, rules):
    """The adoption agent supplies a filtered snapshot of the forge's read-only responses."""
    if rules is None:
        return None
    require(isinstance(rules, dict) and set(rules) == {"default", "branches"}
            and rules["default"] in names and isinstance(rules["branches"], dict)
            and set(rules["branches"]) == set(names), "invalid_branch_rules")
    for row in rules["branches"].values():
        require(isinstance(row, dict) and set(row) == {"protected", "rules"}
                and type(row["protected"]) is bool and isinstance(row["rules"], str)
                and re.fullmatch("[0-9a-f]{64}", row["rules"]), "invalid_branch_rules")
    return rules


def branches(path):
    data = git(path, "for-each-ref", "--format=%(refname:strip=2)", "--sort=refname",
               "--count=" + str(MAX_BRANCHES + 1), "refs/heads/", binary=True)
    try:
        heads = [line.decode() for line in data.splitlines()]
    except UnicodeDecodeError:
        raise Error("branch_inventory", "Branch name cannot be represented as UTF-8") from None
    require(0 < len(heads) <= MAX_BRANCHES, "branch_inventory")
    return heads


def repository(path, branch, rules=None, *, observed=None, revision=None):
    """Inspect local Git without a checkout, fetch or execution of repository code."""
    path = Path(path)
    heads = branches(path) if observed is None else observed
    require(branch in heads, "branch_inventory")
    rules = _rules(heads, rules)
    commit = revision or git(path, "rev-parse", "--verify", "refs/heads/" + branch + "^{commit}")
    files, incomplete = _files(path, commit, heads)
    merges = []
    for line in git(path, "log", "--first-parent", "--merges", "-20", "--format=%H %s", commit, "--").splitlines():
        sha, _, subject = line.partition(" ")
        merges.append(dict(commit=sha, mentions=_mentions(subject, heads),
                           hotfix=bool(re.search(r"\bhotfix\b", subject, re.I))))
    # The signed-off inputs exclude advancing ordinary source heads and transient
    # commit subjects. A changed ref set, workflow, guide or rule needs fresh review.
    boundary = dict(branch=branch, branches=heads, rules=rules,
                    sources=[(f["path"] if f["path"] is not None else {"sha256": f["path_sha256"]},
                              f["mode"], f["oid"]) for f in files], incomplete=incomplete)
    reasons = []
    if incomplete:
        reasons.append("incomplete_sources")
    if not rules:
        reasons.append("unknown_protection")
    elif rules["default"] != branch or not rules["branches"][branch]["protected"]:
        reasons.append("unconfirmed_default")
    if len(heads) != 1:
        reasons.append("multiple_branches")
    deployments = [f for f in files if f.get("deployment")]
    if not deployments or not all(f["declared"] and f["push"] == [branch] for f in deployments):
        reasons.append("uncertain_deployment")
    if branch.lower() == "live" or PRODUCTION.search(branch.replace("_", " ")) or any(f.get("production") for f in files):
        reasons.append("production_review")
    return dict(branch=branch, branches=heads, head=commit, rules=rules, sources=files, merges=merges,
                reasons=reasons, boundary=digest(boundary))


def _basis(row, branch):
    """Distinguish an intended target from a branch that merely exists."""
    rules, files = row["rules"], row["sources"]
    return dict(selected=row["branch"] == branch,
                default=rules["default"] == branch if rules else None,
                protected=rules["branches"][branch]["protected"] if rules else None,
                deployment=any(f.get("declared") and branch in f["push"] for f in files))


def assess(project, rules=None, *, pins=None):
    rules = {} if rules is None else rules
    require(isinstance(rules, dict) and rules.keys() <= project["repos"].keys(), "invalid_branch_rules")
    require(not project_extend.unread(project), "incomplete_inventory")
    observed = {k: repository(repo, project["branch"], rules.get(k),
                              observed=project.get("lane_branches", {}).get(k),
                              revision=(pins or {}).get(k))
                for k, repo in sorted(project["mirrors"].items())}
    names = sorted({n for repo in observed.values() for n in repo["branches"]})
    reasons = sorted({v for r in observed.values() for v in r["reasons"]})
    basis = {n: {k: _basis(v, n) for k, v in observed.items() if n in v["branches"]} for n in names}
    # Components can disagree on their long-lived branches. A mention in
    # prose or history is worth inspecting, never enough to propose a target.
    proposals = [dict(base=n, target=n, components=sorted(parts)) for n, parts in basis.items()
                 if parts.keys() == observed.keys() and all(any(signals.values()) for signals in parts.values())]
    return dict(project=project["id"], branch=project["branch"], repositories=observed, proposed=proposals, basis=basis,
                reasons=reasons, recommendation="review" if reasons else "single_branch",
                boundary=digest({k: v["boundary"] for k, v in observed.items()}))
