"""Compare independent reviews on the same frozen examples, outside live routing."""
import re

from code_review import material, text
from core import digest, require, safe
from delivery import git
from review_protocol import EFFORTS, packet, validate


def historical(repo, base, head, provider, effort):
    safe(provider)
    require(effort in EFFORTS, "invalid_effort")
    for commit in (base, head):
        require(re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", commit)
                and git(repo, "cat-file", "-t", commit) == "commit", "invalid_commit")
    require(base != head and git(repo, "merge-base", base, head) == base, "invalid_range")
    names = git(repo, "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--name-only", "-z",
                base, head, "--", binary=True)
    changed = dict(repo=[text(name) for name in names.split(b"\0")[:-1]])
    project = dict(mirrors=dict(repo=str(repo)), policy={})
    scope = dict(purpose="millwright-historical-review-v1", bases=dict(repo=base), pins=dict(repo=head),
                 provider=provider, effort=effort)
    return packet(scope, *material(project, scope["bases"], scope["pins"], changed))


def compare(repo, study):
    """Defect labels and match decisions come from an independent adjudicator, never the reviewer."""
    cases, arms = study["cases"], study["arms"]
    require(isinstance(cases, list) and 0 < len(cases) <= 128 and isinstance(arms, list)
            and 0 < len(arms) <= 16, "invalid_study")
    heads = {case["head"] for case in cases}
    require(len(heads) == len(cases) and any(case["defects"] for case in cases), "invalid_study")
    seen, results = set(), []
    for arm in arms:
        provider, effort, runs = arm["provider"], arm["effort"], arm["runs"]
        require((provider, effort) not in seen and runs.keys() == heads, "unpaired_review")
        seen.add((provider, effort))
        hits = misses = abstentions = duplicates = dismissed = 0
        outcomes = []
        for case in cases:
            head, labels = case["head"], case["defects"]
            doc = historical(repo, case["base"], head, provider, effort)
            require(isinstance(labels, dict) and all(safe(k) and v in doc["diffs"]
                    for k, v in labels.items()), "invalid_label")
            run = runs[head]
            found = set()
            if run is None:
                abstentions += 1
            else:
                data, matches = run["data"], run["matches"]
                validate(doc, data)
                findings = {digest(f): f for f in data["findings"]}
                require(len(findings) == len(data["findings"]) and findings.keys() == matches.keys(),
                        "unadjudicated_review")
                for key, finding in findings.items():
                    defect = matches[key]
                    if defect is None:
                        dismissed += 1
                        continue
                    require(labels.get(defect) == finding["path"], "invalid_match")
                    if defect in found:
                        duplicates += 1
                    found.add(defect)
            hits += len(found)
            misses += len(labels) - len(found)
            outcomes.append(dict(head=head, reviewed=run is not None, detected=sorted(found),
                                 missed=sorted(labels.keys() - found)))
        results.append(dict(provider=provider, effort=effort, detected=hits, missed=misses, skipped=abstentions,
                            dismissed=dismissed, duplicates=duplicates, outcomes=outcomes))
    return dict(study=digest(study), cases=digest(cases), results=results, live_routing=False)
