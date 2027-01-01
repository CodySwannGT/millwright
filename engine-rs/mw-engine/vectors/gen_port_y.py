"""Record vectors for the readiness and guardrail ports (issue #234).

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_port_y.py
Synthetic inputs only. Writes vectors/guardrail_questions.json and vectors/port_y.json.
"""

import copy
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "engine"))
sys.path.insert(0, str(HERE))

from gen import Ctx, hexed, outcome, with_ctx, write  # noqa: E402
import core  # noqa: E402
import guardrail_answers  # noqa: E402
import guardrail_inventory  # noqa: E402
import guardrail_questions as gq  # noqa: E402
import guardrails  # noqa: E402
import readiness  # noqa: E402
import readiness_outcomes  # noqa: E402
import ticket_refinement  # noqa: E402


def questions_vectors():
    write("guardrail_questions", [dict(
        areas=[[a, ask, [[k, q, e] for k, (q, e) in items.items()]] for a, (ask, items) in gq.AREAS.items()],
        questions=[[n, q["area"], q["ask"], q["examples"]] for n, q in gq.QUESTIONS.items()],
        leads=[[q, list(p)] for q, p in gq.LEADS.items()],
        controls=[[p, q] for p, q in gq.CONTROLS.items()],
        rules=[[r, gq.RULES.get(r)] for r in ("ui.fixture-import", "ui.native-boundary", "ui.raw-color", "ui.view-hook")],
        risks=[[r, sorted(a)] for r, a in gq.RISKS.items()],
    )])


def mission_args():
    base = dict(project="demo", id="ship", title="Ship it", needs=[dict(kind="intake")])
    needs = [
        dict(kind="intake"), dict(kind="delivery"), dict(kind="embedded"), dict(kind="environment"),
        dict(kind="intake", id="x"), dict(kind="objective"), dict(kind="launch"), "intake", None, {},
        dict(kind="capability", id="deploy", environment="prod"),
        dict(kind="capability", id="deploy", environment="prod", expect="restricted"),
        dict(kind="capability", id="deploy", environment="prod", expect="maybe"),
        dict(kind="capability", id="deploy"), dict(kind="capability", id="a b", environment="prod"),
        dict(kind="path", id="p", environment="prod", expect="required"),
        dict(kind="path", id="p", environment="prod", expect="restricted"),
        dict(kind="check", id="lint"), dict(kind="check", id="lint", environment="ci"), dict(kind="check"),
        dict(kind="integration", id="board", action="sync"), dict(kind="integration", id="board", action="a/b"),
        dict(kind="integration", id="board"), dict(kind="decision", id="pricing"), dict(kind="decision", id=5),
        dict(kind="guardrail", id="secrets"), dict(kind="guardrail", id="weather"), dict(kind="guardrail"),
        dict(kind="effort", id="measured", sample=3), dict(kind="effort", id="measured", sample=0),
        dict(kind="effort", id="measured", sample=True), dict(kind="effort", id="measured", sample=1.0),
        dict(kind="effort", id="guessed", sample=3), dict(kind="effort", id="measured"),
        dict(kind="feedback", id="priced", sample=500), dict(kind="feedback", id="guessed", sample=3),
        dict(kind="proxy", id="clicks", outcome="revenue"), dict(kind="proxy", id="a", outcome="a"),
        dict(kind="proxy", id="clicks"), dict(kind="proxy", id="clicks", outcome="revenue", extra=1),
        dict(kind="instrumentation", id="rate", route="web", metric="signup"),
        dict(kind="instrumentation", id="rate", route="web"),
        dict(kind="instrumentation", id="rate", route="web", metric="a b"),
        dict(kind="measurement", id="release.verified"), dict(kind="measurement", id="host.load"),
        dict(kind="measurement", id="nothing.here"), dict(kind="measurement", id="release.verified", unit="fraction"),
        dict(kind="measurement", id="release.verified", unit="seconds"),
        dict(kind="measurement", id="release.verified", scope="client", producers=["a", "b"], freshness=60,
             min_sample=2, filters={"plan": "pro"}),
        dict(kind="measurement", id="release.verified", scope="client", producers=["a", "a"]),
        dict(kind="measurement", id="release.verified", producers=["a"]),
        dict(kind="measurement", id="release.verified", freshness=0),
        dict(kind="measurement", id="release.verified", freshness=True),
        dict(kind="measurement", id="release.verified", min_sample=-1),
        dict(kind="measurement", id="release.verified", filters={"a b": "c"}),
        dict(kind="measurement", id="release.verified", filters=[]),
        dict(kind="measurement", id="release.verified", scope="global"),
    ]
    out = [base, dict(base, title="   "), dict(base, title=5), dict(base, title="x" * 201), dict(base, title="x" * 200),
           dict(base, needs=[]), dict(base, needs={}), dict(base, needs=[dict(kind="intake")] * 2),
           dict(base, owner="me"), dict(base, expected=0), dict(base, expected=-1), dict(base, expected="1"),
           dict(base, expected=True), {k: v for k, v in base.items() if k != "title"},
           {k: v for k, v in base.items() if k != "needs"}, dict(base, id="auto-x"), dict(base, title="a\nb"),
           dict(base, needs=[dict(kind="intake")] * 41)]
    out += [dict(base, needs=[n]) for n in needs]
    return out


def readiness_cases(cases):
    for a in mission_args():
        cases.append({"fn": "readiness.validate", "args": [a],
                      "expect": outcome(lambda a: readiness.validate(copy.deepcopy(a)), a)})
    states = ["ready", "blocked", "partial", "unknown", "restricted"]
    combos = [[]] + [[s] for s in states] + [[a, b] for a in states for b in states] + [
        ["ready", "restricted", "unknown"], ["restricted", "restricted"], ["odd"], ["ready", "odd"]]
    for combo in combos:
        rows = [dict(state=s) for s in combo]
        cases.append({"fn": "readiness.state", "args": [rows], "expect": outcome(readiness.state, rows)})
    cases.append({"fn": "readiness.state", "args": [[{}]], "expect": outcome(readiness.state, [{}])})


def ticket_cases(cases):
    sha = "ab" * 32
    bindings = [
        {}, [], {"Works": ["unit"]}, {"Works": []}, {"Works": ["unit", "unit"]}, {"Works": ["  "]},
        {"Works": [3]}, {"Other": ["unit"]}, {"Works": {"check": "unit", "cases": ["a", "b"]}},
        {"Works": {"check": "unit", "cases": ["a", "a"]}}, {"Works": {"check": " ", "cases": ["a"]}},
        {"Works": {"check": "unit", "cases": []}}, {"Works": {"check": "unit", "cases": "a"}},
        {"Works": {"check": "unit", "cases": ["a"], "must_change": True}},
        {"Works": {"check": "unit", "cases": ["a"], "must_change": 1}},
        {"Works": {"path": "app/x.txt", "exists": True}}, {"Works": {"path": "app/x.txt", "exists": 1}},
        {"Works": {"path": "app/x.txt", "equals": ""}}, {"Works": {"path": "app/x.txt", "contains": " "}},
        {"Works": {"path": "app/x.txt", "contains": "ok"}}, {"Works": {"path": "app/x.txt", "sha256": sha}},
        {"Works": {"path": "app/x.txt", "sha256": sha.upper()}}, {"Works": {"path": "x.txt", "exists": True}},
        {"Works": {"path": "app/../x", "exists": True}}, {"Works": {"path": "app//x", "exists": True}},
        {"Works": {"path": "app\\x", "exists": True}}, {"Works": {"path": "app/\tx", "exists": True}},
        {"Works": {"path": 5, "exists": True}}, {"Works": {"path": "app/x", "glob": "*"}},
        {"Works": {"path": "app/x", "exists": True, "contains": "a"}}, {"Works": "app/x"}, {"Works": None},
        {"Works": {"path": "app/x", "contains": "ok", "must_change": True}},
        {"Works": {"path": "app/x", "contains": "ok", "must_change": False}},
    ]
    for binding in bindings:
        for extra in ({}, {"instrument": "metric"}, {"release_request": None}):
            t = dict(acceptance=["Works", "Also"], verification=binding, **extra)
            cases.append({"fn": "ticket_refinement.validate", "args": [t],
                          "expect": outcome(ticket_refinement.validate, t)})
    t = dict(acceptance=["Works"])
    cases.append({"fn": "ticket_refinement.validate", "args": [t], "expect": outcome(ticket_refinement.validate, t)})
    for t in [{}, dict(title="T", scope=["app/**"], acceptance=["Works"], verification={"Works": ["unit"]}),
              dict(title="T", rules=[], instrument=None, extra=1), dict(title=None)]:
        cases.append({"fn": "ticket_refinement.fingerprint", "args": [t],
                      "expect": outcome(ticket_refinement.fingerprint, t)})
    files = {"app/x.txt": [0o644, hexed("hello ok\n")], "app/empty": [0o644, ""]}
    real = {k: (m, bytes.fromhex(v)) for k, (m, v) in files.items()}
    digest = core.digest(b"hello ok\n")
    for spec in [dict(path="app/x.txt", exists=True), dict(path="app/x.txt", equals="hello ok\n"),
                 dict(path="app/x.txt", equals="hello"), dict(path="app/x.txt", contains="ok"),
                 dict(path="app/x.txt", contains="nope"), dict(path="app/x.txt", sha256=digest),
                 dict(path="app/x.txt", sha256="0" * 64), dict(path="app/missing", exists=True),
                 dict(path="app/empty", exists=True), dict(path="app/x.txt", exists=False),
                 dict(path="app/x.txt", exists=1), dict(path="app/x.txt", glob="*"), dict(path="app/x.txt")]:
        cases.append({"fn": "ticket_refinement.matches", "args": [files, spec],
                      "expect": outcome(ticket_refinement.matches, real, spec)})
    # plan with an inventory given, so `delivery_cases.inventory` is never needed.
    policy = dict(checks=[dict(id="unit", compare_paths=["app/**"]), dict(id="lint")], remote_checks=[dict(id="ci")],
                  review=dict(bindings={"Fast": ["lint"], "Bad": [], "Odd": "lint", "Gone": ["nothing"]}))
    p = dict(id="demo", policy=policy, mirrors={"app": "/m/app"}, preserved_assets={"app": {"logo.png": 1}})
    inventory = {"unit": ["a", "b", "b"], "lint": []}
    criteria = [
        ("Works", ["unit"]), ("Cases", {"check": "unit", "cases": ["a"]}),
        ("Dup", {"check": "unit", "cases": ["b"]}), ("Changed", {"check": "unit", "cases": ["a"], "must_change": True}),
        ("Lint changed", {"check": "lint", "cases": ["a"], "must_change": True}),
        ("File", {"path": "app/x.txt", "contains": "ok"}), ("Exists", {"path": "app/x.txt", "exists": True}),
        ("Logo", {"path": "app/logo.png", "exists": True}), ("Out", {"path": "other/x", "exists": True}),
        ("Scope", {"path": "app/docs/x", "contains": "a"}), ("Private", {"path": "app/.secret", "contains": "a"}),
        ("Fast", None), ("Bad", None), ("Odd", None), ("Gone", None), ("lint", None), ("ci", None), (" ", None),
        ("Plain", None), ("Missing", ["nope"]),
    ]
    acceptance = [k for k, _ in criteria]
    verification = {k: v for k, v in criteria if v is not None}
    base = dict(id="t1", project="demo", scope=["app/src/**", "app/*.txt", "app/*.png"], acceptance=acceptance,
                verification=verification, requirements=["Fast", "Gone", 5, "Bad", "Unbound"],
                exclusions=["Odd"])
    p["policy"]["omit_private"] = {"app/.secret": True}
    variants = [base, dict(base, instrument="metric"), dict(base, release_request=True, acceptance=acceptance + [
        ticket_refinement.RELEASE]), dict(base, consultation=True, role="foreman")]
    for t in variants:
        for review in (policy["review"], dict(policy["review"], require_bindings=True)):
            pp = dict(p, policy=dict(policy, review=review))
            cases.append({"fn": "ticket_refinement.plan", "args": [pp, t, inventory],
                          "expect": outcome(lambda pp, t: ticket_refinement.plan(None, pp, t, inventory), pp, t)})
    product = dict(p, policy=dict(policy, product=True))
    for scenario in (None, "checkout", "space"):
        t = dict(base, acceptance=["browser", "checkout", "Plain"], verification={})
        if scenario:
            t["scenario"] = scenario
        cases.append({"fn": "ticket_refinement.plan", "args": [product, t, inventory],
                      "expect": outcome(lambda pp, t: ticket_refinement.plan(None, pp, t, inventory), product, t)})
        cases.append({"fn": "ticket_refinement.checks", "args": [product, t, inventory],
                      "expect": outcome(lambda pp, t: sorted(ticket_refinement.checks(pp, t, inventory)), product, t)})
    # A PRD-backed criterion reads the PRD record.
    prd_rows = [["prd", "prd1", dict(acceptance=["Plain"], rev=2)]]
    pp = dict(p, policy=dict(policy, prd_checks={"prd1": dict(revision=2, journeys=[
        dict(cases=[dict(acceptance=["Plain"])])])}))
    for t in (dict(base, prd="prd1"), dict(base, prd="prd2")):
        with_ctx(cases, ticket_refinement.plan, [pp, t, inventory], rows=prd_rows)
        cases[-1]["fn"] = "ticket_refinement.plan_store"
    # feedback over stored proofs and runs.
    criteria_rows = [dict(index=0, path="app/x", operator="contains", matched=False),
                     dict(index=1, matched=True, matched_before=True),
                     dict(index=2, missing=True, extra=1),
                     dict(index=3, change_problem="unchanged", matched=True)]
    runs = {"r1": dict(review=dict(criteria=criteria_rows, companions={"t2": [dict(index=0, matched=False)] * 9})),
            "r2": dict(review=dict(criteria=[dict(index=1, matched=True, matched_before=True)])),
            "r3": dict()}
    proofs = {"c-pass": dict(passed=True, state="done", run="r1"),
              "c-run": dict(passed=False, state="running", run="r1"),
              "c-int": dict(passed=False, state="interrupted", run="r1"),
              "c-int2": dict(passed=False, state="interrupted", run="r1", reason="host_lost"),
              "c-fail": dict(passed=False, state="done", run="r1"),
              "c-same": dict(passed=False, state="done", run="r1", reason="acceptance_unchanged"),
              "c-same2": dict(passed=False, state="done", run="r2", reason="acceptance_unchanged"),
              "c-empty": dict(passed=False, state="done", run="r3"),
              "c-norun": dict(passed=False, state="done", run="r9")}
    rows = [["verification", k, v] for k, v in runs.items()] + [["proof", k, v] for k, v in proofs.items()]
    for candidate in [None, "", "c-none", *proofs]:
        t = dict(id="t1") if candidate is None else dict(id="t1", candidate=candidate)
        with_ctx(cases, ticket_refinement.feedback, [t], rows=rows)
        cases[-1]["fn"] = "ticket_refinement.feedback"


def inventory_files():
    files = {
        ".github/workflows/ci.yml": "jobs:\n  test:\n    steps:\n      - run: pytest --cov-fail-under=0\n"
                                    "      - run: ruff check . || true\n      - run: npx eslint src\n"
                                    "      - run: ./scripts/custom.sh\n      - run: gitleaks detect\n",
        ".pre-commit-config.yaml": "repos:\n  - hooks:\n      - id: mypy\n",
        ".husky/pre-push": "npm test\nsemgrep --config auto\n",
        "Makefile": "test:\n\tpytest\nlint:\n\truff check .\n\tbandit -r src\n",
        "package.json": "{\"scripts\": {\"test\": \"jest\", \"lint\": \"eslint .\"}}\n",
        "pyproject.toml": "[tool.pytest.ini_options]\naddopts = \"--cov-fail-under=85\"\n",
        "setup.cfg": "[tool:pytest]\naddopts = --cov-fail-under=0\n",
        "src/payments/stripe_checkout.py": "def charge():\n    pass\n",
        "src/login/session.py": "x = 1\n",
        "tests/test_checkout.py": "def test_ok():\n    assert True\n",
        "web/src/App.test.tsx": "it('works', () => {})\n",
        "docs/billing.md": "money\n",
        ".env": "SECRET=1\n",
        "bin/broken": "\xff",
        "Gemfile": "gem 'rubocop'\n",
        ".eslintrc.json": "{\"rules\": {\"no-unused-vars\": \"error\"}}\n",
        "src/app.py": "import os\n",
    }
    raw = {k: v.encode("latin-1") if k == "bin/broken" else v.encode() for k, v in files.items()}
    raw[".github/workflows/bad.yml"] = b"\xff\xfe"
    return raw


def inventory_report(raw):
    return dict(revision="a" * 40, gaps=["one"], skipped=[], files={"Makefile": "f" * 64},
                rules=[
                    dict(path=".github/workflows/ci.yml", line=4, kind="threshold", id="coverage.fail_under",
                         tool="pytest", value=0),
                    dict(path="pyproject.toml", line=2, kind="threshold", id="coverage.fail_under", tool="coverage",
                         value=85.0),
                    dict(path="pyproject.toml", line=2, kind="threshold", id="complexity.max", tool="ruff",
                         value="tight"),
                    dict(path=".eslintrc.json", line=1, kind="rule", id="no-unused-vars", tool="ESLint"),
                    dict(path="Makefile", line=3, kind="policy", id="lint", tool="make"),
                    dict(path="Makefile", line=3, kind="exception", id="noqa", tool="ruff"),
                    dict(path="src/app.py", line=9, kind="rule", id="E501", tool="ruff"),
                    dict(path=".github/workflows/ci.yml", line=5, kind="rule", id="secret-scan", tool="gitleaks"),
                ])


def guardrail_cases(cases):
    for text in ["", "Take card payment online", "Login with SSO and passwords", "Store customer emails",
                 "Public launch with traffic", "Upload files to S3 storage", "billing/invoice.py", "PAYMENT",
                 "auth tokens", "a/b/c", "personal data and PII", "checkout", "Subscriptions"]:
        cases.append({"fn": "guardrail_inventory.hints", "args": [text],
                      "expect": outcome(lambda t: sorted(guardrail_inventory.hints(t)), text)})
    raw = inventory_files()
    report = inventory_report(raw)
    hexed_files = {k: v.hex() for k, v in raw.items()}
    native = {"lint": dict(cases={"x.rule": dict(severity="error")}, paths=["app/src/**"])}
    records = {}
    for repository, nat in (("app", None), ("app", native), ("web", {})):
        args = [hexed_files, report, repository, nat]
        result = outcome(guardrail_inventory.capture, raw, report, repository, nat)
        cases.append({"fn": "guardrail_inventory.capture", "args": args, "expect": result})
        if "ok" in result:
            records[repository] = result["ok"]
    small = {k: v for k, v in hexed_files.items() if not k.startswith("src/")}
    cases.append({"fn": "guardrail_inventory.capture", "args": [small, dict(report, files={}), "app", None],
                  "expect": outcome(guardrail_inventory.capture, {k: bytes.fromhex(v) for k, v in small.items()},
                                    dict(report, files={}), "app", None)})
    # Commands behind variables, starters and their options; lines of a manifest that allow a rule.
    starters = {
        "Makefile": "check:\n" + "".join("\t" + line + "\n" for line in [
            'FOO=1 BAR="x y" npm run lint', "npm -w pkg run eslint", "pnpm exec jest", "npx --yes prettier --check .",
            "cargo +nightly clippy", "cargo clippy", "uv run --with ruff ruff check", "poetry run mypy src",
            "go run ./cmd/audit", "go run honnef.co/go/tools/cmd/staticcheck", "go tool golangci-lint run",
            "bundle exec rubocop", "python3 -m pytest", "python -X dev -m mypy", 'python3 -c "print(1)"',
            "periphery scan", "periphery", "npm install eslint", "exec semgrep --config auto",
            "make lint; gitleaks detect && trivy fs .", "swift run swiftlint", "mint run swiftformat",
            "A='q' B=(x) eslint", "yarn --cwd web run stylelint", "uv run ./tools/lint", "bun x", "cargo --version",
            "PYTHONPATH=. python3.12 -I -m ruff check ."]),
        "Cargo.toml": '[lints.clippy]\nunwrap_used = { level = "allow" }\nexpect_used = "deny"\n'
                      'todo = { level = \'allow\', priority = 1 }\n',
    }
    starters_report = dict(report, rules=[
        dict(path="Cargo.toml", line=2, kind="rule", id="clippy::unwrap_used", tool="manifest"),
        dict(path="Cargo.toml", line=3, kind="rule", id="clippy::expect_used", tool="manifest"),
        dict(path="Cargo.toml", line=4, kind="rule", id="clippy::todo", tool="quality"),
        dict(path="Cargo.toml", line=2, kind="rule", id="clippy", tool="clippy"),
        dict(path="Cargo.toml", line=3, kind="rule", id="semgrep", tool="manifest", value="allow"),
    ])
    hexed_starters = {k: v.encode().hex() for k, v in starters.items()}
    cases.append({"fn": "guardrail_inventory.capture", "args": [hexed_starters, starters_report, "app", None],
                  "expect": outcome(guardrail_inventory.capture, {k: v.encode() for k, v in starters.items()},
                                    starters_report, "app", None)})
    huge = {"Makefile": "74" * (300 * 1024)}
    bare = dict(report, rules=[])
    cases.append({"fn": "guardrail_inventory.capture", "args": [huge, bare, "app", None],
                  "expect": outcome(guardrail_inventory.capture, {"Makefile": bytes.fromhex(huge["Makefile"])},
                                    bare, "app", None)})
    # summarize over captured records and synthetic verified controls.
    verified = [("tests", dict(stage="verification", rule="r1", authority="blocking", control="paired")),
                ("tests", dict(stage="verification", rule="r2", authority="blocking", control="missed")),
                ("style", dict(stage="verification", rule="r3", authority="advisory", control="paired",
                               repositories=[])),
                ("syntax", dict(stage="verification", rule="r4", authority="blocking", control="paired",
                                repositories=["app"])),
                ("syntax", dict(stage="verification", rule="r5", authority="blocking", control="paired",
                                repositories=[]))]
    changes = dict(observations=[dict(property="types", change="config_removed"),
                                 dict(property="credentials", change="tool_added")])
    for state in ("current", "partial", "unknown"):
        for history in ((), ("tests",), ("monitoring", "types")):
            for recs in (records, {}, {"app": dict(records["app"], unresolved=0)}):
                args = ["demo", state, recs, verified, ["money"], list(history), changes]
                cases.append({"fn": "guardrails.summarize", "args": args,
                              "expect": outcome(lambda *a: guardrails.summarize(*a[:5], set(a[5]), a[6]), *args)})
    args = ["demo", "current", records, [], [], [], None]
    cases.append({"fn": "guardrails.summarize", "args": args,
                  "expect": outcome(lambda *a: guardrails.summarize(*a[:5], set(a[5]), a[6]), *args)})
    # changes against a stored index.
    if "app" in records:
        rec = records["app"]
        prior = dict(rec, revision="b" * 40)
        for old_rec, sources, parser in [(prior, {"app": "b" * 40}, None), (rec, {"app": "a" * 40}, None),
                                         (prior, {"app": "c" * 40}, None), (prior, {"app": "b" * 40}, "other"),
                                         (dict(prior, counts={}, sources={}), {"app": "b" * 40}, None),
                                         (dict(prior, counts=dict(rec["counts"], journeys=2, monitoring=1)),
                                          {"app": "b" * 40}, None)]:
            stored = dict(old_rec)
            if parser:
                stored["parser"] = parser
            blob = core.canonical(dict(guardrails={"app": stored}, guardrail_changes={"kept": 1})).encode()
            rows = [["index", "demo", dict(sources=sources, readiness=core.digest(blob))]]
            with_ctx(cases, guardrail_inventory.changes, ["demo", {"app": rec}], rows=rows, artifacts=[blob.hex()])
            cases[-1]["fn"] = "guardrail_inventory.changes"
        with_ctx(cases, guardrail_inventory.changes, ["demo", {"app": rec}])
        cases[-1]["fn"] = "guardrail_inventory.changes"
        # One coverage floor on each side, lowered or raised under the same setting.
        for before, after, setting in [(80, 50, "s"), (50, 80, "s"), (80, 50, "t"), (80.5, 0, "s")]:
            def floored(threshold, revision, name=setting):
                item = dict(threshold=threshold, setting=name if threshold == before else "s")
                return dict(rec, revision=revision, counts=dict(rec["counts"], coverage=1),
                            sources=dict(rec["sources"], coverage=[item]))
            old_rec, new_rec = floored(before, "b" * 40), floored(after, "a" * 40)
            blob = core.canonical(dict(guardrails={"app": old_rec})).encode()
            rows = [["index", "demo", dict(sources={"app": "b" * 40}, readiness=core.digest(blob))]]
            with_ctx(cases, guardrail_inventory.changes, ["demo", {"app": new_rec}], rows=rows,
                     artifacts=[blob.hex()])
            cases[-1]["fn"] = "guardrail_inventory.changes"
        rows = [["index", "demo", dict(sources={"app": "b" * 40}, readiness="0" * 64)]]
        with_ctx(cases, guardrail_inventory.changes, ["demo", {"app": rec}], rows=rows)
        cases[-1]["fn"] = "guardrail_inventory.changes"
    # How answers key their records and read cited files.
    for project, question in [("demo", "code.bugs"), ("x", "y")]:
        cases.append({"fn": "guardrail_answers.key", "args": [project, question],
                      "expect": outcome(guardrail_answers.key, project, question)})


def outcomes_cases(cases):
    base = dict(attempts=2, verified_outcomes=1, cost=dict(unknown_attempts=0, cash_unconfirmed=0),
                verification=dict(controls=3, unavailable=0), improvements=dict(attempted=1, unmeasured=0),
                human_interventions=dict(missing_attribution=0), compute=dict(missing_input=0))
    variants = [base, dict(base, attempts=0), dict(base, verified_outcomes=0),
                dict(base, cost=dict(unknown_attempts=1, cash_unconfirmed=0)),
                dict(base, verification=dict(controls=0, unavailable=0)),
                dict(base, improvements=dict(attempted=0, unmeasured=2)),
                dict(base, human_interventions=dict(missing_attribution=1), compute=dict(missing_input=3)),
                dict(base, attempts=[], verified_outcomes=[], cost=dict(unknown_attempts=0, cash_unconfirmed=1)),
                {k: v for k, v in base.items() if k != "compute"}]
    for data in variants:
        cases.append({"fn": "readiness_outcomes.factory", "args": [data],
                      "expect": outcome(readiness_outcomes._factory, copy.deepcopy(data))})


def main():
    questions_vectors()
    cases = []
    readiness_cases(cases)
    ticket_cases(cases)
    guardrail_cases(cases)
    outcomes_cases(cases)
    write("port_y", cases)


if __name__ == "__main__":
    main()
