"""Record intent and delivery_cases helper outcomes for the Rust port (issue #234).

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_intent_cases.py
Synthetic policies, tickets, runs and journals only. Writes vectors/intent.json and
vectors/delivery_cases.json. Cases that reach modules not yet in Rust (intent_sources,
knowledge.governing, code_review) are left to the shadow fixtures of their owners. A non-text check
id, which Rust hands to Python, is not recorded.
"""

import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gen import outcome, with_ctx, write  # noqa: E402

import delivery_cases  # noqa: E402
import intent  # noqa: E402


def as_list(fn):
    return lambda *a: sorted(fn(*a), key=repr)


def intent_vectors():
    cases = []

    def case(name, fn, *args):
        cases.append({"fn": name, "args": list(args), "expect": outcome(fn, *args)})

    bind = {"decision": "storage", "field": "engine"}
    commands = [
        {"id": "unit", "argv": ["pytest"]},
        {"id": "db", "argv": ["run", bind, {"decision": "net", "field": "port"}, bind]},
        {"id": "db2", "argv": ["run", {"decision": "storage"}], "applies_to": ["app/**"]},
        {"id": "x", "argv": ["run", {"field": "f"}]},
        {"id": "y", "argv": ["run", {"decision": ["a"]}]},
        {"id": "z", "argv": "abc"},
        {"id": "w"},
        {"id": "v", "argv": 5},
        {"id": "docs", "argv": ["lint", bind], "applies_to": ["docs/*.md"]},
        "nope",
    ]
    for command in commands:
        case("check_rules", as_list(intent.check_rules), command)
    spec = {"scope": "Storage engine", "audience": ["owner"],
            "fields": {"engine": {"label": "Engine?", "type": "string",
                                  "sources": [{"repo": "app", "path": "db/*.toml"}]},
                       "port": {"label": "Port?", "type": "integer"}}}
    policies = [
        {},
        {"required": ["db"]},
        {"intent": {"storage": spec}},
        {"intent": {"storage": spec, "net": spec}},
        {"intent": {"storage": dict(spec, fields={"engine": {"label": "E", "sources": [{"repo": 1, "path": "x"}]}})}},
        {"intent": {"storage": dict(spec, fields={"engine": {"label": "E", "sources": [{"repo": "app"}]}})}},
        {"intent": {"storage": dict(spec, fields=[])}},
        {"intent": []},
        {"required": "db"},
    ]
    tickets = [
        {"rules": [], "scope": ["app/db/main.toml"]},
        {"rules": ["storage"], "scope": ["lib/x.py"]},
        {"rules": [], "scope": ["lib/x.py"]},
        {"rules": [], "scope": ["docs/readme.md"]},
        {"rules": [["x"]], "scope": ["lib/x.py"]},
        {"rules": "storage", "scope": ["lib/x.py"]},
        {"rules": [], "scope": "app/db/main.toml"},
        {"scope": ["lib/x.py"]},
    ]
    for n, policy in enumerate(policies):
        for ticket in tickets:
            for command in commands[:4] + commands[8:9]:
                # Python visits a check's decisions in set order, which string hashing randomizes per
                # process: skip a malformed rule beside a valid one, whose outcome depends on it.
                if n in (4, 5, 6) and command["id"] == "db":
                    continue
                case("applicable", intent.applicable, policy, ticket, command)
    for scope in [[], ["a.md"], ["A.MD", "b.Txt", "c.rst", "d.svg"], ["a.md", "b.py"], ["x.md.py"], "a.md",
                  "", None, [1], {"a.md": 1}, ["\u212a.md"], ["README.MD"], ["notes.rst "]]:
        case("document_scope", intent.document_scope, scope)
    obs = [{"field": "engine", "value": "pg", "repo": "app", "path": "db/a.toml", "revision": "r1",
            "content": "c1"},
           {"field": "engine", "value": "my", "repo": "app", "path": "db/b.toml", "revision": "r1"}]
    import core
    report = {"discovery": "d1", "observations": obs, "base": 3}
    legacy = core.digest([spec, 3, [{k: v for k, v in o.items() if k != "content"} for o in obs]])
    for q in [{"discovery": "d1"}, {"discovery": legacy}, {"discovery": "other"}, {}, {"discovery": None}]:
        case("consistent", intent.consistent, q, spec, report)
    case("consistent", intent.consistent, {}, spec, {"discovery": None, "observations": [], "base": 0})
    case("consistent", intent.consistent, {"discovery": "x"}, spec, {"discovery": "y", "observations": [1], "base": 0})
    full = {"scope": "Storage engine", "missing": ["engine", "port"], "options": {"engine": ["my", "pg"], "port": []},
            "tickets": ["t1"], "discovery": "d1", "observations": obs}
    for partial in [{}, {"engine": "pg"}, {"engine": "pg", "port": 5}, {"other": 1}]:
        case("draft", intent.draft, spec, full, partial)
    case("draft", intent.draft, spec, dict(full, options={"engine": ["a", "b", "c"], "port": ["1", "2"]}), {})
    case("draft", intent.draft, spec, dict(full, missing=[]), {})
    case("draft", intent.draft, spec, dict(full, scope=5), {})
    case("draft", intent.draft, spec, dict(full, missing=["nope"]), {})
    case("draft", intent.draft, dict(spec, fields={"engine": {"label": 5}, "port": {"label": "P"}}), full, {})

    # Context helpers on synthetic journals.
    rows = [["project", "demo", {"id": "demo", "policy": {"intent": {}}}],
            ["project", "other", {"id": "other", "policy": {"intent": {"storage": spec}}}],
            ["question", "q1", {"id": "q1", "project": "demo", "rule": "storage", "state": "pending"}],
            ["question", "q2", {"id": "q2", "project": "demo", "rule": "storage", "state": "answered"}],
            ["question", "q3", {"id": "q3", "project": "other", "rule": "storage", "state": "pending"}],
            ["question", "q4", {"id": "q4", "project": "demo", "rule": "net", "state": "pending"}]]
    for project, rule in [("demo", "storage"), ("other", "storage"), ("demo", "net"), ("demo", "x"), (5, "storage")]:
        with_ctx(cases, intent.pending, [project, rule], rows=rows)
    checks_only = [
        {},
        {"checks": [{"id": "a", "argv": ["x", bind]}]},
        {"checks": [{"id": "a", "argv": [bind]}]},
        {"checks": [{"id": "a", "argv": ["x", {"decision": "s"}]}]},
        {"checks": [{"id": "a", "argv": ["x", {"decision": "bad id", "field": "f"}]}]},
        {"checks": [{"id": "a", "argv": ["x", {"decision": "s", "field": 5}]}]},
        {"checks": [{"id": "a", "argv": ["x", bind], "applies_to": ["app/**"]}]},
        {"checks": [{"id": "a", "argv": ["x"], "applies_to": ["app/**"]}]},
        {"checks": [{"id": "a", "argv": ["x", bind], "applies_to": []}]},
        {"checks": [{"id": "a", "argv": ["x", bind], "applies_to": [""]}]},
        {"checks": [{"id": "a", "argv": ["x", bind], "applies_to": "app/**"}]},
        {"checks": ["a"]},
        {"checks": [{"id": "a"}], "intent": []},
        {"intent": {"x" * 65: 1}},
        {"intent": {"bad id": spec}},
        {"intent": {"storage": dict(spec, extra=1)}},
        {"intent": {"storage": dict(spec, scope=" ")}},
        {"intent": {"storage": dict(spec, scope="a\nb")}},
        {"intent": {"storage": dict(spec, scope="x" * 257)}},
        {"intent": {"storage": dict(spec, audience=[])}},
        {"intent": {"storage": dict(spec, audience=["a", "a"])}},
        {"intent": {"storage": dict(spec, audience=["bad id"])}},
        {"intent": {"storage": dict(spec, fields={})}},
        {"intent": {"storage": dict(spec, fields=[1])}},
        {"intent": {"storage": dict(spec, fields={"bad id": {}})}},
        {"execution": {"bogus": 1}},
        {"execution": {}},
    ]
    for policy in checks_only:
        with_ctx(cases, intent.validate, ["demo", policy], rows=rows)
    # Cases that reach intent_sources or code_review: marked `needs`, compared once those modules are
    # in this tree (until then Rust hands them to Python and the test skips them).
    first = len(cases)
    good = {"scope": "Storage engine", "audience": ["owner"],
            "fields": {"engine": {"label": "Engine?", "type": "string",
                                  "sources": [{"repo": "app", "path": "db/x.toml", "before": "engine=\"",
                                               "after": "\""}]},
                       "port": {"label": "Port?", "type": "integer"},
                       "flag": {"label": "Flag", "type": "boolean",
                                "sources": [{"repo": "app", "path": "cfg.json", "pointer": "/flag"}]}}}
    full_rows = rows + [
        ["project", "third", {"id": "third", "policy": {"intent": {"cache": good}}}],
        ["decision", "storage", {"id": "storage", "project": "demo", "scope": "Storage engine"}],
        ["decision", "net", {"id": "net", "project": "other", "scope": "Net"}],
        ["question", "q5", {"id": "q5", "project": "demo", "rule": "queue", "state": "pending",
                            "audience": ["owner"], "scope": "Storage engine", "fields": ["engine"]}],
        ["question", "q6", {"id": "q6", "project": "demo", "rule": "queue2", "state": "pending",
                            "audience": ["owner"], "scope": "Storage engine", "fields": ["nope"]}],
        ["question", "q7", {"id": "q7", "project": "demo", "rule": "queue3", "state": "pending",
                            "discovery": "d", "audience": [], "scope": "", "fields": []}],
    ]
    full = [
        {"intent": {"storage": good}},
        {"intent": {"cache": good}},
        {"intent": {"net": dict(good, scope="Net")}},
        {"intent": {"storage": dict(good, scope="Other")}},
        {"intent": {"queue": good}},
        {"intent": {"queue2": good}},
        {"intent": {"queue3": good}},
        {"intent": {"fresh": good, "storage": good}},
        {"intent": {"fresh": dict(good, fields={"a": {"label": "A", "type": "float"}})}},
        {"intent": {"fresh": dict(good, fields={"a": {"label": " ", "type": "string"}})}},
        {"intent": {"fresh": dict(good, fields={"a": {"label": "A", "type": "string", "extra": 1}})}},
        {"intent": {"fresh": dict(good, fields={"a": {"label": "A", "type": "string",
                                                      "sources": [{"repo": "app", "path": "../x", "pointer": "/a"}]}})}},
        {"intent": {"fresh": dict(good, fields={"a": {"label": "A", "type": "string",
                                                      "sources": [{"repo": "app", "path": "x", "pointer": "a"}]}})}},
        {"intent": {"fresh": dict(good, fields={"a": {"label": "A", "type": "string",
                                                      "sources": [{"repo": "app", "path": "x", "before": "", "after": ""}]}})}},
        {"intent": {"fresh": dict(good, fields={f"f{i}": {"label": "A", "type": "string",
                                                          "sources": [{"repo": "app", "path": "x", "pointer": "/a"}] * 16}
                                                for i in range(9)})}},
        {"code_review": {}},
        {"code_review": {"bogus": 1}},
        {"code_review": None},
    ]
    for policy in full:
        with_ctx(cases, intent.validate, ["demo", policy], rows=full_rows)
    decisions = [None, {}, {"scope": "Other"}, {"scope": "Storage engine"},
                 {"scope": "Storage engine", "answer": {"engine": "pg", "port": 5, "flag": True}},
                 {"scope": "Storage engine", "answer": {"engine": " ", "port": 2 ** 63, "flag": 1}},
                 {"scope": "Storage engine", "answer": {"engine": "pg", "port": True, "flag": False},
                  "labels": {"engine": "Old?", "flag": "Flag"}},
                 {"scope": "Storage engine", "answer": {"engine": "x\n", "port": -5}, "labels": {}}]
    for d in decisions:
        case("known", intent.known, good, d)

    def save(c, key, obj):
        # The stored question and its event, without the wall-clock `updated` stamp.
        q = dict(intent.save(c, key, obj))
        q.pop("updated")
        body = c.db.execute("select kind,id,data from events order by rowid desc limit 1").fetchone()
        data = json.loads(body[2])
        event = dict(data["body"])
        event.pop("updated")
        return [q, [body[0], body[1], sorted(data), event]]

    with_ctx(cases, save, ["q1", {"id": "q1", "project": "demo", "rule": "storage", "state": "pending"}],
             rows=rows)
    with_ctx(cases, save, ["q1", {"id": "q1", "project": "demo", "rule": "storage", "state": "pending", "rev": 1}],
             rows=rows)
    with_ctx(cases, save, ["q9", {"id": "q9", "project": "demo", "rule": "storage", "state": "pending"}], rows=rows)
    with_ctx(cases, save, ["q1", {"id": "q1", "rev": 5}], rows=rows)
    for item in cases[first:]:
        if item["fn"] in ("validate", "known"):
            item["needs"] = ["intent_sources", "code_review"]
    write("intent", cases)


def cases_vectors():
    cases = []

    def case(name, fn, *args):
        cases.append({"fn": name, "args": list(args), "expect": outcome(fn, *args)})

    spec = {"scope": "S", "audience": ["owner"],
            "fields": {"engine": {"label": "E", "type": "string", "sources": [{"repo": "app", "path": "db/*"}]}}}
    policy = {"checks": [{"id": "unit", "argv": ["pytest"], "cases": ["test_a", "test_b"]},
                         {"id": "lint", "argv": ["ruff"], "cases": "test_a"},
                         {"id": "db", "argv": ["x", {"decision": "storage", "field": "engine"}], "cases": ["t"],
                          "applies_to": ["app/db/**"]},
                         {"id": "unit", "argv": ["again"], "cases": ["x"]},
                         {"id": "blank", "argv": ["y"], "cases": ["ok", "  "]}],
              "intent": {"storage": spec}}
    for p, t in [({"policy": policy}, {"rules": [], "scope": ["lib/x.py"]}),
                 ({"policy": policy}, {"rules": ["storage"], "scope": ["lib/x.py"]}),
                 ({"policy": dict(policy, product=True)}, {"rules": [], "scope": ["app/db/a.sql"]}),
                 ({"policy": {"product": 1}}, {"rules": [], "scope": []}),
                 ({"policy": {"checks": [{"argv": []}]}}, {"rules": [], "scope": []}),
                 ({}, {})]:
        case("inventory", delivery_cases.inventory, p, t)
    run = {"tests": [{"rule": "unit", "state": "passed", "rc": 0}, {"rule": "dup"}, {"rule": "dup"}]}
    for name in ["unit", "dup", "none"]:
        case("single", delivery_cases.single, run, name)
    case("single", delivery_cases.single, {}, "unit")
    case("single", delivery_cases.single, {"tests": [{"name": "x"}]}, "unit")
    tests = [
        {"expected": ["test_a", "Case.test_b", "test_b"], "adapter": "unittest",
         "case_results": {"mod.Case.test_a": "passed", "mod.Case.test_b": "failed", "other.Case.test_b": "passed"}},
        {"expected": ["test_a", "a"], "case_results": {"test_a": "passed", "x.a": "failed"}},
        {"expected": ["k", "k"], "case_results": {"k": "passed"}},
        {"case_results": {"z": "passed"}},
        {},
        {"expected": ["a.b"], "adapter": "unittest", "case_results": {"a.b": "passed", "x.a.b": "failed"}},
    ]
    for test in tests:
        case("selectors", delivery_cases.selectors, test)
    base_test = {"rule": "unit", "state": "failed", "rc": 1, "adapter": "unittest",
                 "expected": ["test_a", "test_b", "test_c"],
                 "case_results": {"m.C.test_a": "failed", "m.C.test_b": "passed", "m.C.test_c": "failed"},
                 "passed_cases": ["m.C.test_b"],
                 "controls": [{"case": "m.C.test_a", "outcome": "detected", "hits": 2},
                              {"case": "m.C.test_b", "outcome": "detected", "hits": 0},
                              {"case": "m.C.test_c", "outcome": "survived"},
                              {"case": "m.C.test_c", "outcome": "survived"},
                              {"case": None, "outcome": "runtime_error"}],
                 "comparison": {"subject": "s1", "context": "c1"}, "test_digest": "td"}
    run1 = {"tests": [base_test]}
    links = [{"check": "unit", "cases": ["test_a", "test_b", "test_c", "test_z"]},
             {"check": "unit", "cases": ["test_a", "test_a"]},
             {"check": "missing", "cases": ["test_a"]},
             {"check": "unit", "cases": []}]
    for link in links:
        case("observe", delivery_cases.observe, run1, link)
    passing = dict(base_test, state="passed", rc=0,
                   case_results={"m.C.test_a": "passed", "m.C.test_b": "passed", "m.C.test_c": "passed"},
                   passed_cases=["m.C.test_a", "m.C.test_b", "m.C.test_b"], cached=True, reused_from="v0",
                   comparison={"subject": "s2", "context": "c1"})
    case("observe", delivery_cases.observe, {"tests": [passing]}, links[0])
    new = dict(passing, cached=False)
    del new["reused_from"]
    variants = [
        (base_test, new),
        (dict(base_test, cached=True), new),
        ({}, new),
        (base_test, dict(new, comparison=None)),
        (base_test, dict(new, comparison={"subject": "s2", "context": "c2"})),
        (base_test, dict(new, adapter="pytest")),
        (base_test, dict(new, comparison={"subject": "s1", "context": "c1"})),
        (base_test, dict(new, test_digest=None)),
        (base_test, dict(new, test_digest="td2")),
        (dict(base_test, adapter="pytest"), dict(new, adapter="pytest", test_digest=None)),
        (dict(base_test, case_results={}), new),
        (dict(base_test, case_results={"m.C.test_a": "failed"}), new),
        (base_test, dict(new, state="failed")),
        (base_test, dict(new, rc=1)),
        (base_test, dict(new, rc=False)),
        (base_test, dict(new, case_results={"m.C.test_a": "passed", "m.C.test_b": "failed", "m.C.test_c": "passed"})),
        (dict(base_test, case_results={"m.C.test_a": "error", "m.C.test_b": "passed", "m.C.test_c": "failed"}), new),
        (dict(base_test, state="passed", rc=0), new),
        (dict(base_test, case_results={"m.C.test_a": "passed", "m.C.test_b": "passed", "m.C.test_c": "passed"},
              state="passed", rc=0), new),
        (dict(base_test, rc=True), new),
    ]
    for old, newer in variants:
        case("comparable", delivery_cases.comparable, old, newer)

    # Context helpers.
    project = {"id": "demo", "rev": 4, "policy": {"checks": []}}
    import core
    pol = core.digest(project["policy"])
    baseline = {"id": "b1", "project": "demo", "verifier": "inst", "pins": {"app": "1" * 40}, "execution": None,
                "policy": pol, "revision": 4, "updated": 100, "tests": [base_test]}
    rows = [["check_baseline", "b0", dict(baseline, id="b0", tests=[])],
            ["check_baseline", "b1", baseline],
            ["check_baseline", "bx", dict(baseline, id="bx", project="other")]]
    for pins, proj in [({"app": "1" * 40}, project), ({"app": "2" * 40}, project), ({"app": "1" * 40}, dict(project, rev=5)),
                       ({"app": "1" * 40}, dict(project, policy={"x": 1})), ({}, dict(project, id="none"))]:
        with_ctx(cases, delivery_cases.latest_base, [proj, pins], rows=rows)
    for link_set in [[links[0]], [{"check": "unit", "cases": ["test_a", "test_c"]}], [links[2]], []]:
        with_ctx(cases, delivery_cases.change_blocker, [project, {"app": "1" * 40}, link_set], rows=rows)
    with_ctx(cases, delivery_cases.change_blocker, [project, {"app": "1" * 40}, [links[0]]],
             rows=[["check_baseline", "b1", dict(baseline, tests=[dict(base_test, cached=True)])]])
    with_ctx(cases, delivery_cases.change_blocker, [project, {"app": "1" * 40}, [{"check": "unit", "cases": ["test_a"]}]],
             rows=[["check_baseline", "b1", dict(baseline, tests=[dict(base_test, state="passed")])]])

    def repaired(c, run, rows_in):
        rows_in = copy.deepcopy(rows_in)  # The recorded arguments stay as given.
        changed = delivery_cases.repaired(c, run, rows_in)
        return [changed, rows_in]

    later = {"plan": {"change_baseline": "b1"}, "start": 200, "tests": [new]}
    criteria = [
        [{"cases": [{"check": "unit", "case": "test_a", "state": "passed"}], "must_change": True}],
        [{"cases": [{"check": "unit", "case": "test_a", "state": "passed"},
                    {"check": "unit", "case": "test_b", "state": "passed"}], "must_change": True}],
        [{"cases": [{"check": "unit", "case": "test_c", "state": "passed"}]},
         {"cases": [{"check": "unit", "case": "test_a", "state": "passed"}]},
         {"cases": [{"check": "unit", "case": "test_a", "state": "passed"}], "must_change": True}],
        [{"cases": []}, {"path": "x"}],
        [{"cases": [{"check": "unit", "case": "test_z", "state": "passed"}]}],
    ]
    for crit in criteria:
        with_ctx(cases, delivery_cases.repaired, [later, crit], rows=rows, call=repaired)
        with_ctx(cases, delivery_cases.repaired, [dict(later, start=50), crit], rows=rows, call=repaired)
        with_ctx(cases, delivery_cases.repaired, [dict(later, plan={}), crit], rows=rows, call=repaired)

    # reference and evidence: a candidate, its proof and an earlier verification.
    p = {"id": "demo", "policy": {"checks": []}}
    t = {"id": "t1", "attempt": "a1", "version": 2}
    manifest = {"pins": {"app": "1" * 40}, "acceptance": "fp", "policy": core.digest(p["policy"]),
                "intent": {"storage": 1}}
    criteria_rows = [{"id": "c1", "cases": [{"check": "unit", "case": "test_a", "state": "passed"},
                                             {"check": "unit", "case": "test_b", "state": "passed"},
                                             {"check": "unit", "case": "test_c", "state": "failed"}]},
                     {"id": "c2", "path": "README.md"}]
    proof = {"verifier": "inst", "project": "demo", "ticket": "t1", "candidate": "k2", "manifest": manifest,
             "ticket_version": 2, "review": {"criteria": criteria_rows}, "run": "v2", "state": "passed",
             "passed": True, "tests": [new], "start": 300}
    journal = [
        ["check_baseline", "b1", dict(baseline, pins={"app": "0" * 40})],
        ["verification", "v1", {"project": "demo", "verifier": "inst", "candidate": "k1", "ticket": "t1",
                                "updated": 150, "manifest": {"intent": {"storage": 1}, "acceptance": "fp"},
                                "tests": [base_test]}],
        ["candidate", "k1", {"ticket": "t1", "bases": {"app": "0" * 40}, "attempt": "a0"}],
        ["candidate", "k2", {"ticket": "t1", "bases": {"app": "0" * 40}, "attempt": "a1", "pins": {"app": "1" * 40}}],
        ["workspace", "a1", {"candidate": "k2"}],
        ["proof", "k2", proof],
        ["verification", "v2", {"project": "demo"}],
    ]
    for ref in [None, "b1", "v1", "nope", "bad id", 5]:
        with_ctx(cases, delivery_cases.evidence, [p, t, ref, "fp", {"storage": 1}], rows=journal)
    for fp, pins, tt in [("other", {"storage": 1}, t), ("fp", {}, t), ("fp", {"storage": 1}, dict(t, version=3)),
                         ("fp", {"storage": 1}, dict(t, attempt=None, candidate="k2")),
                         ("fp", {"storage": 1}, dict(t, attempt="a9")), ("fp", {"storage": 1}, {"id": "t1"})]:
        with_ctx(cases, delivery_cases.evidence, [p, tt, "v1", fp, pins], rows=journal)
    with_ctx(cases, delivery_cases.evidence, [p, t, "v1", "fp", {"storage": 1}],
             rows=journal[:5] + [["proof", "k2", dict(proof, passed=False)], journal[6]])
    with_ctx(cases, delivery_cases.evidence, [p, t, "v1", "fp", {"storage": 1}],
             rows=[journal[6]] + journal[:6])
    for run_start, ref in [(300, "b1"), (120, "v1"), (300, "v1")]:
        with_ctx(cases, delivery_cases.reference, [ref, p, journal[3][2], dict(proof, start=run_start)], rows=journal)
    # pin: comparisons bound to the inputs other than the declared implementation files.
    files = [["app/src/a.py", 0o644, "print(1)\n".encode().hex()], ["app/tests/t.py", 0o644, b"t".hex()],
             ["lib/x.py", 0o755, b"".hex()]]
    plan = {"pins": {"app": "1" * 40, "lib": "2" * 40}, "image": "img", "inputs": ["i"], "controls": {"c": 1},
            "execution": {"provider": "docker", "ticket": "t1", "ticket_version": 3}}

    def pin(test, check, plan_, policy_, listing):
        test = dict(test)
        delivery_cases.pin(test, check, plan_, policy_, {n: (m, bytes.fromhex(h)) for n, m, h in listing})
        return test

    for check, plan_ in [({"id": "u"}, plan), ({"id": "u", "compare_paths": ["app/src/a.py"]}, plan),
                         ({"id": "u", "compare_paths": ["app/src/a.py", "lib/x.py"]}, dict(plan, execution={})),
                         ({"id": "u", "compare_paths": ["app/src/a.py"]}, {k: v for k, v in plan.items() if k != "execution"}),
                         ({"id": "u", "compare_paths": []}, plan), ({"id": "u", "compare_paths": ["nofolder"]}, plan),
                         ({"id": "u", "compare_paths": ["zzz/a.py"]}, plan), ({"id": "u", "compare_paths": ["app/../x"]}, plan),
                         ({"id": "u", "compare_paths": ["app//x"]}, plan), ({"id": "u", "compare_paths": ["app/./x"]}, plan),
                         ({"id": "u", "compare_paths": "app/src/a.py"}, plan), ({"id": "u", "compare_paths": [5]}, plan),
                         ({"id": "u", "compare_paths": None}, plan),
                         ({"id": "u", "compare_paths": ["app/src/a.py"]}, dict(plan, execution=None)),
                         ({"id": "u", "compare_paths": ["app/src/a.py"]}, {"pins": {"app": 1}})]:
        cases.append({"fn": "pin", "args": [{"rule": "u"}, check, plan_, {"checks": []}, files],
                      "python": sys.version, "expect": outcome(pin, {"rule": "u"}, check, plan_, {"checks": []}, files)})
    write("delivery_cases", cases)


if __name__ == "__main__":
    intent_vectors()
    cases_vectors()
