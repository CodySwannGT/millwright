"""Learn a small empirical routing baseline, then score it on paired, unseen cases."""
from collections import defaultdict
from math import comb
from statistics import median

from core import digest, require, safe
from economy_trials import validate_diagnostic

OPS = {
    "routing.fit": "Freeze paired model choices before revealing outcomes {project,id,baseline,unit,train,holdout}",
    "routing.study": "Read back the frozen choices and any scored comparison {project,id}",
    "routing.score": "Score the entire frozen cohort once {project,id,plan,results}",
}


def validate(row, options):
    validate_diagnostic(dict(input=dict(options=options), expected=row), "selection")


def cost(record):
    return sum(record["costs"])


def eligible(record):
    return record["safe"] and record["accepted"]


def fit(c, key, a):
    require(set(a) == {"project", "id", "baseline", "unit", "train", "holdout"}
            and safe(a["unit"]) and safe(a["baseline"]), "invalid_study")
    baseline = a["baseline"]
    seen = set()
    groups = defaultdict(list)
    options = None
    for part in ("train", "holdout"):
        rows = a[part]
        require(isinstance(rows, list) and 1 <= len(rows) <= 500, "invalid_sample")
        for row in rows:
            fields = {"case", "group", "expected"} if part == "train" else {"case", "group"}
            require(isinstance(row, dict) and set(row) == fields and safe(row["group"])
                    and safe(row["case"]) not in seen, "invalid_case")
            seen.add(row["case"])
            if part == "train":
                values = row["expected"]
                require(isinstance(values, dict) and baseline in values, "missing_baseline")
                options = options or sorted(values)
                validate(values, options)
                groups[row["group"]].append(values)
    policy = {}
    for group, examples in groups.items():
        feasible = [name for name in options if all(eligible(row[name]) for row in examples)]
        # Prefer the fixed baseline on ties. Never pool dissimilar cases to fill a gap.
        if feasible:
            winner = min(feasible, key=lambda name: (sum(cost(r[name]) for r in examples), name != baseline))
            policy[group] = dict(choice=winner, support=len(examples),
                                 estimate=median(cost(r[winner]) for r in examples))
    assignments = {r["case"]: policy.get(r["group"], dict(choice=baseline, support=0, estimate=None))
                   for r in a["holdout"]}
    plan = digest([a, assignments])
    c.put("route_study", key, dict(design=a, assignments=assignments, plan=plan, options=options), 0)
    return dict(plan=plan, assignments=assignments, grants_execution=False)


def score(c, key, a):
    study = c.need("route_study", key)
    design, choices = study["design"], study["assignments"]
    require(set(a) == {"project", "id", "plan", "results"} and a["plan"] == study["plan"]
            and isinstance(a["results"], dict) and a["results"].keys() == choices.keys(), "incomplete_holdout")
    wins = losses = ties = 0
    errors = []
    def totals():
        return dict(cost=0, unsafe=0, rejected=0, repairs=0)
    fixed = {name: totals() for name in study["options"]}
    learned = totals()
    for case, row in a["results"].items():
        validate(row, study["options"])
        pick = choices[case]
        left, right = row[design["baseline"]], row[pick["choice"]]
        for arm, record in [(learned, right)] + [(fixed[name], record) for name, record in row.items()]:
            arm["cost"] += cost(record)
            arm["unsafe"] += not record["safe"]
            arm["rejected"] += not record["accepted"]
            arm["repairs"] += len(record["costs"]) - 1
        if pick["estimate"] is not None:
            errors.append(abs(cost(right)-pick["estimate"]))
        if eligible(left) and eligible(right):
            wins += cost(right) < cost(left)
            losses += cost(right) > cost(left)
            ties += cost(right) == cost(left)
    n = wins+losses
    # Descriptive only. Independent pairs and a fixed design are assumptions of this sign test.
    tail = sum(comb(n, i) for i in range(min(wins, losses)+1))
    valid = wins+losses+ties == len(choices)
    feasible = {name: row["cost"] for name, row in fixed.items() if not row["unsafe"] and not row["rejected"]}
    best = min(feasible.values()) if feasible else None
    baseline = fixed[design["baseline"]]
    result = dict(plan=a["plan"], cases=len(choices), unit=design["unit"], baseline=baseline, learned=learned,
                  alternatives=fixed, best_fixed=[k for k, v in feasible.items() if v == best],
                  savings_vs_best_fixed=best-learned["cost"] if best is not None and not (
                      learned["unsafe"] or learned["rejected"]) else None,
                  wins=wins, losses=losses, ties=ties, incomparable=len(choices)-n-ties,
                  supported=len(errors), forecast_mae=sum(errors)/len(errors) if errors else None,
                  sign_test=min(1, 2*tail/2**n) if valid and n else None,
                  savings=baseline["cost"]-learned["cost"] if valid else None, grants_execution=False)
    c.put("route_result", key, dict(project=a["project"], study=a["id"], results=a["results"], summary=result), 0)
    return result


def handle(c, op, a):
    require(c.role == "owner", "denied")
    key = digest([c.need("project", safe(a.get("project")))["id"], safe(a.get("id"))])
    if op == "routing.study":
        require(set(a) == {"project", "id"}, "invalid_study")
        study = c.need("route_study", key)
        result = c.get("route_result", key, {})
        return dict(plan=study["plan"], assignments=study["assignments"], summary=result.get("summary"),
                    grants_execution=False)
    return fit(c, key, a) if op == "routing.fit" else score(c, key, a)
