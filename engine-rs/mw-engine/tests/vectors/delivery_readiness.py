"""Vectors for engine/delivery_readiness.py.
Run: python3 -I -B engine-rs/mw-engine/tests/vectors/delivery_readiness.py

Synthetic policies, runs and stored records only. `browser` cases stop before the Docker probe."""

import copy
import hashlib
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import common  # noqa: E402
from common import CLOCK, Cases  # noqa: E402

import delivery_checks as checks  # noqa: E402
import delivery_environment as environments  # noqa: E402
import delivery_readiness as dr  # noqa: E402
from core import canonical, digest  # noqa: E402

PENDING = ("knowledge.pins", "delivery.heads", "delivery_inputs.limits")
cases = Cases("delivery_readiness")


def fresh_ids():
    # Rust restarts its seeded IDs before the call (`reset_test_ids`), as each request does.
    common._count[0] = 0


def call_wrap(c, name, policy, command, driver):
    fresh_ids()
    return dr.wrap(c.home / name, policy, command, driver=driver)


def call_attach(spec, policy):
    dr.attach_commands(spec, policy)
    return spec


def call_seal(c, run):
    dr.seal(c, run)
    return run


CALLS = {
    "validate": lambda c, cfg: dr.validate(cfg),
    "explicit": lambda c, cfg: dr.explicit(cfg),
    "enroll": lambda c, policy, *prior: dr.enroll(policy, *prior),
    "contract": lambda c, policy: dr.contract(policy),
    "start": lambda c: [digest(dr.START), len(dr.START)],
    "wrap": call_wrap,
    "unwrap": lambda c, token, text: list(dr.unwrap(token, text)),
    "browser": lambda c, name, instance, artifact, policy: dr.browser(name, instance, pathlib.Path(artifact), policy),
    "confirm_staging": lambda c, proof, stage: dr.confirm_staging(proof, stage),
    "attach_commands": lambda c, spec, policy: call_attach(spec, policy),
    "observations": lambda c, run: dr.observations(run),
    "receipt": lambda c, run: dr.receipt(run).decode(),
    "seal": call_seal,
    "confirm": lambda c, run, expected: dr.confirm(c, run, expected),
    "record": lambda c, run, policy: dr.record(c, run, policy),
    "failed": lambda c, project: bool(dr.failed(c, project)),
    "assess": lambda c, project: dr.assess(c, project),
}


def add(name, fn, args, rows=None, files=None):
    call = CALLS[fn]
    cases.add(name, fn, args, lambda c: call(c, *copy.deepcopy(args)), rows=rows, files=files, pending=PENDING)


# validate and explicit
CFGS = {
    "empty": {},
    "not dict": [],
    "none": None,
    "unknown key": dict(extra=1),
    "required": dict(mode="required"),
    "disabled": dict(mode="disabled"),
    "bad mode": dict(mode="sometimes"),
    "mode list": dict(mode=["required"]),
    "requires": dict(requires=["sqlite", "seed"]),
    "requires empty": dict(requires=[]),
    "requires not list": dict(requires="sqlite"),
    "requires dup": dict(requires=["sqlite", "sqlite"]),
    "requires bad name": dict(requires=["Sqlite"]),
    "requires digit": dict(requires=["1abc"]),
    "requires long": dict(requires=["a" * 64]),
    "requires too long": dict(requires=["a" * 65]),
    "requires many": dict(requires=[f"r{i}" for i in range(33)]),
    "requires 32": dict(requires=[f"r{i}" for i in range(32)]),
    "requires int": dict(requires=[1]),
    "requires disabled": dict(mode="disabled", requires=["sqlite"]),
    "disabled empty requires": dict(mode="disabled", requires=[]),
    "adapter archive": dict(adapter="archive"),
    "adapter empty": dict(adapter=""),
    "adapter int": dict(adapter=3),
    "adapter none": dict(adapter=None),
    "adapter custom": dict(adapter="postgres"),
    "archive schema": dict(adapter="archive", schema="x"),
    "schema without adapter": dict(schema="create table t(x)"),
    "sqlite ok": dict(adapter="sqlite", schema="create table t(x);", counts=dict(t=0)),
    "sqlite seed": dict(adapter="sqlite", schema="create table t(x);", seed="insert into t values(1);",
                        counts=dict(t=1), requires=["seed"]),
    "sqlite blank schema": dict(adapter="sqlite", schema=" \n\t", counts=dict(t=0)),
    "sqlite no schema": dict(adapter="sqlite", counts=dict(t=0)),
    "sqlite seed int": dict(adapter="sqlite", schema="x", seed=1, counts=dict(t=0)),
    "sqlite counts empty": dict(adapter="sqlite", schema="x", counts={}),
    "sqlite counts list": dict(adapter="sqlite", schema="x", counts=["t"]),
    "sqlite count negative": dict(adapter="sqlite", schema="x", counts=dict(t=-1)),
    "sqlite count bool": dict(adapter="sqlite", schema="x", counts=dict(t=True)),
    "sqlite count float": dict(adapter="sqlite", schema="x", counts=dict(t=1.0)),
    "sqlite count big": dict(adapter="sqlite", schema="x", counts=dict(t=2**63)),
    "sqlite table name": dict(adapter="sqlite", schema="x", counts={"bad-name": 1}),
    "sqlite table underscore": dict(adapter="sqlite", schema="x", counts={"_t9": 1}),
    "sqlite table unicode": dict(adapter="sqlite", schema="x", counts={"tablé": 1}),
    "sqlite empty": dict(adapter="sqlite", schema="x", counts=dict(t=0), requires=["empty", "sqlite"]),
    "too large": dict(adapter="sqlite", schema="x" * 70000, counts=dict(t=0)),
    "unicode schema": dict(adapter="sqlite", schema="é" * 20000, counts=dict(t=0)),
}
for name, cfg in CFGS.items():
    add(f"validate {name}", "validate", [cfg])
    if isinstance(cfg, dict):
        add(f"explicit {name}", "explicit", [cfg])

# enroll
for name, (policy, prior) in {
    "plain": ({}, None),
    "not dict": ([], None),
    "explicit": (dict(environment=dict(mode="required")), None),
    "explicit rules": (dict(environment=dict(requires=["sqlite"]), required=["unit"]), None),
    "explicit listed": (dict(environment=dict(adapter="archive"), required=[dr.CONTROL]), dict(required=[dr.CONTROL])),
    "explicit rules not list": (dict(environment=dict(mode="required"), required="unit"), None),
    "listed without prior": (dict(required=[dr.CONTROL]), None),
    "listed prior empty": (dict(required=[dr.CONTROL]), {}),
    "listed prior string": (dict(required=[dr.CONTROL]), dict(required="x" + dr.CONTROL)),
    "listed prior int": (dict(required=[dr.CONTROL]), dict(required=5)),
    "listed removed": (dict(required=["unit", dr.CONTROL]), dict(required=[dr.CONTROL])),
    "disabled listed": (dict(environment=dict(mode="disabled"), required=[dr.CONTROL]), dict(required=[dr.CONTROL])),
    "reserved check": (dict(checks=[dict(id=dr.CONTROL)]), None),
    "reserved remote": (dict(remote_checks=["x", dict(id=dr.CONTROL)]), None),
    "checks not list": (dict(checks=dict(id=dr.CONTROL)), None),
    "invalid environment": (dict(environment=dict(mode="x")), None),
    "rollout": (dict(required=["millwright.progressive", "millwright.progressive"]), None),
}.items():
    add(f"enroll {name}", "enroll", [policy] if prior is None else [policy, prior])

# contract
POLICIES = {
    "empty": {},
    "invalid": dict(environment=dict(mode="x")),
    "disabled": dict(environment=dict(mode="disabled")),
    "required": dict(environment=dict(mode="required")),
    "requires": dict(environment=dict(requires=["sqlite"])),
    "sqlite": dict(environment=dict(adapter="sqlite", schema="x", counts=dict(b=1, a=2), requires=["sqlite", "seed"])),
    "sqlite seeded": dict(environment=dict(adapter="sqlite", schema="x", seed="y", counts=dict(b=1, a=2),
                                           requires=["seed", "sqlite"])),
    "sqlite empty": dict(environment=dict(adapter="sqlite", schema="x", seed="y", counts=dict(b=1, a=2),
                                          requires=["seed", "empty"])),
    "custom adapter": dict(environment=dict(adapter="postgres")),
    "product": dict(product=True),
    "product adapter": dict(product={"x": 1}, environment=dict(adapter="sqlite", schema="x", counts=dict(t=1))),
    "product orchard": dict(product=True, environment=dict(adapter="orchard", requires=["http", "queue"])),
    "prd checks": dict(prd_checks={"a": 1}),
    "image": dict(product=True, image="python:latest"),
    "image same": dict(product=True, image=checks.PYTHON),
    "remote required": dict(remote_checks=[1], environment=dict(mode="required")),
    "remote alone": dict(remote_checks=[1], environment=dict(adapter="archive")),
    "remote checks": dict(remote_checks=[1], checks=[1], environment=dict(adapter="archive")),
    "remote inactive": dict(remote_checks=[1]),
    "missing need": dict(environment=dict(requires=["http", "fresh", "attest"])),
    "policy list": [],
    "environment list": dict(environment=[]),
}
for name, policy in POLICIES.items():
    add(f"contract {name}", "contract", [policy])

add("start digest", "start", [])

# wrap
ART = "f" * 64
FILES = {"art.tar": dict(text="archive bytes"), ART: dict(text="named by digest")}
SQLITE = dict(adapter="sqlite", schema="create table t(x);", counts=dict(t=1, s=0), seed="insert into t values(1);",
              requires=["seed"])
for name, (art, policy, command, driver) in {
    "inactive": ("art.tar", {}, ["python3", "-c", "x"], False),
    "inactive driver": ("art.tar", {}, ["a", "b", "c", "d", "e", "f"], True),
    "inactive driver short": ("art.tar", {}, ["a"], True),
    "driver string": ("art.tar", {}, "abcdef", True),
    "driver dict": ("art.tar", {}, {"a": 1}, True),
    "driver none": ("art.tar", {}, None, True),
    "missing": ("art.tar", dict(environment=dict(requires=["http"])), ["x"], False),
    "invalid": ("art.tar", dict(environment=dict(mode="x")), ["x"], False),
    "archive": ("art.tar", dict(environment=dict(mode="required")), ["python3", "-m", "unittest"], False),
    "archive driver": ("art.tar", dict(environment=dict(mode="required")), ["a", "b", "c", "d", "e"], True),
    "named artifact": (ART, dict(environment=dict(mode="required")), ["x"], False),
    "missing artifact": ("absent.tar", dict(environment=dict(mode="required")), ["x"], False),
    "sqlite": ("art.tar", dict(environment=SQLITE), ["x"], False),
    "sqlite empty": ("art.tar", dict(environment=dict(SQLITE, requires=["empty"])), ["x"], False),
    "orchard": ("art.tar", dict(product=True), ["x"], True),
    "string command": ("art.tar", dict(environment=dict(mode="required")), "xy", False),
}.items():
    add(f"wrap {name}", "wrap", [art, policy, command, driver], rows=[], files=FILES)

# unwrap
NONCE = "mw-baseline-abc:"
DBS = {"fixture.sqlite": dict(t=1)}
GOOD = dict(artifact=ART, uid=65534, interfaces=["lo"], files=2, sqlite="3.45.0",
            databases={"fixture.sqlite": dict(counts=dict(t=1), sha256="a" * 64)})
TOKEN = [NONCE, ART, DBS]


def report(obj):
    return NONCE + canonical(obj) + "\n"


for name, (token, text) in {
    "no token": (None, "plain output"),
    "empty token": ([], "plain output"),
    "ok": (TOKEN, report(GOOD) + "app output\n"),
    "ok prefix": (TOKEN, "warning\n" + report(GOOD) + "rest"),
    "prefix without newline": (TOKEN, "warning" + report(GOOD)),
    "no nonce": (TOKEN, "nothing here"),
    "no newline": (TOKEN, NONCE + canonical(GOOD)),
    "nonce twice": (TOKEN, report(GOOD) + NONCE),
    "bad json": (TOKEN, NONCE + "{oops\n"),
    "list": (TOKEN, NONCE + "[1]\n"),
    "failed source": (TOKEN, report(dict(failed="source"))),
    "failed fixture": (TOKEN, report(dict(failed="fixture"))),
    "failed repeat": (TOKEN, report(dict(failed="repeat"))),
    "failed other": (TOKEN, report(dict(failed=7))),
    "failed list": (TOKEN, report(dict(failed=[1]))),
    "wrong artifact": (TOKEN, report(dict(GOOD, artifact="b" * 64))),
    "wrong uid": (TOKEN, report(dict(GOOD, uid=0))),
    "uid float": (TOKEN, report(dict(GOOD, uid=65534.0))),
    "interfaces": (TOKEN, report(dict(GOOD, interfaces=["lo", "eth0"]))),
    "databases list": (TOKEN, report(dict(GOOD, databases=[]))),
    "databases extra": (TOKEN, report(dict(GOOD, databases=dict(GOOD["databases"], other={})))),
    "row not dict": (TOKEN, report(dict(GOOD, databases={"fixture.sqlite": 1}))),
    "counts differ": (TOKEN, report(dict(GOOD, databases={"fixture.sqlite": dict(counts=dict(t=2), sha256="a" * 64)}))),
    "bad sha": (TOKEN, report(dict(GOOD, databases={"fixture.sqlite": dict(counts=dict(t=1), sha256="A" * 64)}))),
    "empty databases": ([NONCE, ART, {}], report(dict(GOOD, databases={}))),
    "token databases list": ([NONCE, ART, []], report(GOOD)),
    "token short": ([NONCE, ART], report(GOOD)),
    "existing id": (TOKEN, report(dict(GOOD, id="old", probe="p"))),
}.items():
    add(f"unwrap {name}", "unwrap", [token, text])

# browser: only paths that never reach the Docker probe
for name, policy in {"inactive": {}, "missing": dict(product=True, environment=dict(requires=["fresh"])),
                     "archive": dict(environment=dict(mode="required"))}.items():
    add(f"browser {name}", "browser", ["mw-x", "inst", "/nowhere/art.tar", policy])

# confirm_staging
BEFORE = dict(id="i1", databases={"a": 1}, artifact="x")
ORCH = dict(plan=dict(environment=dict(active=True, adapter="orchard")), integrated=dict(baseline=BEFORE))
for name, (proof, stage) in {
    "same start": (ORCH, dict(baseline=dict(BEFORE, id="i2"))),
    "same id": (ORCH, dict(baseline=BEFORE)),
    "no baseline": (ORCH, {}),
    "changed": (ORCH, dict(baseline=dict(BEFORE, id="i2", artifact="y"))),
    "archive": (dict(plan=dict(environment=dict(active=True, adapter="archive"))), {}),
    "inactive": (dict(plan=dict(environment=dict(active=False, adapter="orchard"))), {}),
}.items():
    add(f"confirm_staging {name}", "confirm_staging", [proof, stage])

# attach_commands
SPEC = dict(environment=dict(active=True, missing=[]), commands=[], remote=[])
for name, (spec, policy) in {
    "attach": (SPEC, dict(static_only=True)),
    "not static": (SPEC, dict(static_only=1)),
    "has commands": (dict(SPEC, commands=[dict(id="x")]), dict(static_only=True)),
    "remote": (dict(SPEC, remote=[1]), dict(static_only=True)),
    "missing": (dict(SPEC, environment=dict(active=True, missing=["x"])), dict(static_only=True)),
    "inactive": (dict(SPEC, environment=dict(active=False, missing=[])), dict(static_only=True)),
    "commands none": (dict(SPEC, commands=None), dict(static_only=True)),
}.items():
    add(f"attach_commands {name}", "attach_commands", [spec, policy])

# observations and receipt
PROBE_START = digest(dr.START)
PROBE_ORCH = digest(environments.PROBE)
obs = lambda i, probe=PROBE_START, dbs=None: dict(id=f"n{i}", probe=probe, artifact="art",
                                                   databases=dbs if dbs is not None else {"fixture.sqlite": {}})
ROUTE = dict(selected="docker", requires=[])
EXEC = dict(decision=digest(ROUTE), clean=True, provider="docker", artifact="art")
RUN = dict(project="p", candidate="cand", verifier="v", key="k", run="r1", evidence=["e0"],
           manifest=dict(artifact="art", policy="pol"),
           plan=dict(environment=dict(active=True, adapter="archive", missing=[]), commands=[dict(id="unit")],
                     prd_checks={"g": dict(pending=False, suite=[dict(id="c1")]), "h": dict(pending=True, suite=[])},
                     drivers="d"),
           tests=[dict(rule="unit", baseline=obs(1)), dict(rule="extra", baseline=obs(9))],
           prd_reviews={"g": dict(observations=[dict(case="c1", baseline=obs(2))])})
ORCH_RUN = dict(RUN, plan=dict(RUN["plan"], environment=dict(active=True, adapter="orchard", missing=[])),
                integrated=dict(baseline=obs(5, PROBE_ORCH)))
EXEC_RUN = copy.deepcopy(RUN)
EXEC_RUN["plan"]["execution"] = ROUTE
for t in EXEC_RUN["tests"]:
    t["execution"] = EXEC
EXEC_RUN["prd_reviews"]["g"]["observations"][0]["execution"] = EXEC
RUNS = {
    "archive": RUN,
    "orchard": ORCH_RUN,
    "execution": EXEC_RUN,
    "execution unclean": dict(EXEC_RUN, tests=[dict(EXEC_RUN["tests"][0], execution=dict(EXEC, clean=1))]),
    "rule mismatch": dict(RUN, tests=[dict(rule="other", baseline=obs(1))]),
    "suite mismatch": dict(RUN, prd_reviews={"g": dict(observations=[dict(case="c2", baseline=obs(2))])}),
    "tests string": dict(RUN, tests="u"),
    "tests dict": dict(RUN, tests={"a": 1}),
    "duplicate ids": dict(RUN, prd_reviews={"g": dict(observations=[dict(case="c1", baseline=obs(1))])}),
    "wrong probe": dict(RUN, tests=[dict(rule="unit", baseline=obs(1, "x"))]),
    "no baseline": dict(RUN, tests=[dict(rule="unit")]),
    "databases differ": dict(RUN, tests=[dict(rule="unit", baseline=obs(1, dbs={"x": 1}))]),
    "missing": dict(RUN, plan=dict(RUN["plan"], environment=dict(active=True, adapter="archive", missing=["x"]))),
    "no records": dict(RUN, plan=dict(RUN["plan"], commands=[], prd_checks={})),
}
for name, run in RUNS.items():
    add(f"observations {name}", "observations", [run])
    add(f"receipt {name}", "receipt", [run])

# seal, confirm, record and failed with a store
for name, run in {"active": RUN, "inactive": dict(RUN, plan=dict(RUN["plan"], environment=dict(active=False))),
                  "broken": dict(RUN, tests=[])}.items():
    add(f"seal {name}", "seal", [run], rows=[])
RECEIPT = dr.receipt(RUN)
REF = hashlib.sha256(RECEIPT).hexdigest()
EXPECTED = RUN["plan"]["environment"]
SEALED = copy.deepcopy(RUN)
SEALED["manifest"]["environment"] = dict(EXPECTED, receipt=REF)
SEALED["evidence"].append(REF)
SEALED["plan"]["drivers"] = checks.driver_digest()
SEALED["plan"]["environment"] = EXPECTED
ART_FILES = {f"artifacts/{REF}": dict(text=RECEIPT.decode())}
for name, (run, expected) in {
    "ok": (SEALED, EXPECTED),
    "inactive": (SEALED, dict(EXPECTED, active=False)),
    "no receipt": (RUN, EXPECTED),
    "not in evidence": (dict(SEALED, evidence=[]), EXPECTED),
    "other drivers": (dict(SEALED, plan=dict(SEALED["plan"], drivers="x")), EXPECTED),
    "receipt int": (dict(SEALED, manifest=dict(SEALED["manifest"], environment=dict(EXPECTED, receipt=5)),
                         evidence=[5]), EXPECTED),
}.items():
    add(f"confirm {name}", "confirm", [run, expected], rows=[], files=ART_FILES)
add("confirm absent artifact", "confirm", [SEALED, EXPECTED], rows=[])
for name, run in {"passed": dict(RUN, passed=True), "failed reason": dict(RUN, passed=False, reason=dr.FAILURE),
                  "failed other": dict(RUN, passed=False, reason="x"),
                  "inactive": dict(RUN, passed=True, plan=dict(RUN["plan"], environment=dict(active=False)))}.items():
    add(f"record {name}", "record", [run, dict(environment=dict(mode="required"))], rows=[])
POLICY = dict(environment=dict(mode="required"))
OBS_ROW = ["environment_observation", "p", dict(project="p", passed=False, policy=digest(POLICY), run="r",
                                                 candidate="c", id="p", rev=1, updated=CLOCK)]
for name, (project, rows) in {
    "none": (dict(id="p", policy=POLICY), []),
    "failed": (dict(id="p", policy=POLICY), [OBS_ROW]),
    "other policy": (dict(id="p", policy={}), [OBS_ROW]),
    "passed": (dict(id="p", policy=POLICY), [["environment_observation", "p", dict(OBS_ROW[2], passed=True)]]),
}.items():
    add(f"failed {name}", "failed", [project], rows=rows)

# assess
VERIFIED = ["verified", "p", dict(verification="r1", candidate="cand", pins={"main": "a"}, id="p", rev=1)]
VERIFICATION = ["verification", "r1", dict(SEALED, passed=True, project="p", verifier="INSTANCE", run="r1",
                                           candidate="cand", ticket="t1", start={"x": 1},
                                           manifest=dict(SEALED["manifest"], policy=digest(POLICY), intent=[],
                                                         pins={"main": "a"}), id="r1", rev=1)]
TICKET = ["ticket", "t1", dict(project="p", id="t1", rev=1)]
PROOF = ["proof", "cand", dict(run="r1", id="cand", rev=1)]
SYSTEM = ["system", "instance", dict(uuid="INSTANCE", paused=False, autonomous=False, slots=1, id="instance", rev=1)]
for name, (project, rows) in {
    "disabled": (dict(id="p", policy=dict(environment=dict(mode="disabled"))), []),
    "not requested": (dict(id="p", policy={}), []),
    "invalid": (dict(id="p", policy=dict(environment=dict(mode="x"))), []),
    "missing": (dict(id="p", policy=dict(environment=dict(requires=["http"]))), []),
    "failed": (dict(id="p", policy=POLICY), [OBS_ROW]),
    "unproven": (dict(id="p", policy=POLICY), []),
    "binding without verification": (dict(id="p", policy=POLICY), [VERIFIED]),
    "binding verification int": (dict(id="p", policy=POLICY), [["verified", "p", dict(VERIFIED[2], verification=5)]]),
    "binding not passed": (dict(id="p", policy=POLICY), [VERIFIED, ["verification", "r1",
                                                                     dict(VERIFICATION[2], passed=False)], TICKET]),
    "binding other verifier": (dict(id="p", policy=POLICY), [VERIFIED, VERIFICATION, TICKET, PROOF]),
    "binding without ticket": (dict(id="p", policy=POLICY), [VERIFIED, VERIFICATION]),
    "binding pins": (dict(id="p", policy=POLICY), [SYSTEM, VERIFIED, VERIFICATION, TICKET, PROOF]),
    "binding other run": (dict(id="p", policy=POLICY), [SYSTEM, VERIFIED, VERIFICATION, TICKET,
                                                         ["proof", "cand", dict(PROOF[2], run="r0")]]),
    "binding other policy": (dict(id="p", policy=dict(POLICY, extra=1)), [SYSTEM, VERIFIED, VERIFICATION, TICKET, PROOF]),
    "binding without proof": (dict(id="p", policy=POLICY), [SYSTEM, VERIFIED, VERIFICATION, TICKET]),
    "execution policy": (dict(id="p", policy=dict(POLICY, execution=dict(requires=["fresh_vm"]))), []),
}.items():
    add(f"assess {name}", "assess", [project], rows=rows)
cases.write()
