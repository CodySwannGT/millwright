"""Vectors for engine/readiness_operations.py.
Run: python3 -I -B engine-rs/mw-engine/tests/vectors/readiness_operations.py"""

import copy
import hashlib
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from common import CLOCK, Cases  # noqa: E402

import readiness_operations as ro  # noqa: E402
from core import digest  # noqa: E402

PENDING = ("delivery.heads",)
cases = Cases("readiness_operations")

CALLS = {
    "order": lambda c, kind, key: ro.order(c, kind, key),
    "fresh": lambda c, stamp, age: ro.fresh(stamp, age),
    "grant": lambda c, p, ref, purpose, evidence, *origin: ro.grant(c, p, ref, purpose, evidence, *origin),
    "broker_read": lambda c, p, ref: ro.broker_read(c, p, ref),
    "read_verdict": lambda c, read, at: ro._read_verdict(read, at),
    "route_action": lambda c, p, r, action: ro.route_action(c, p, r, action),
    "integration": lambda c, p, key, action: ro.integration(c, p, key, action),
    "worker": lambda c, p, key: ro.worker(c, p, key),
    "automation": lambda c, p: ro.automation(c, p),
    "signed_record": lambda c, r: ro.signed_record(c, r),
    "readback_scope": lambda c, p, d, r: ro.readback_scope(c, p, d, r),
    "delivery": lambda c, p, *flag: ro.delivery(c, p, include_readback=flag[0] if flag else True),
    "assess": lambda c, p, need: ro.assess(c, p, need),
}


def add(name, fn, args, rows=None, files=None):
    call = CALLS[fn]
    cases.add(name, fn, args, lambda c: call(c, *copy.deepcopy(args)), rows=rows, files=files, pending=PENDING)


KEY = {"keys/k1": dict(text="secret", mode="600")}
project = dict(id="p", rev=2, policy={}, mirrors={})
grant = dict(project="p", enabled=True, expires=CLOCK + 100, action="read", actors=["owner"], file="k1",
             url="https://api.example", rev=4)
system = ["system", "instance", dict(uuid="u1", paused=False, autonomous=True, slots=2)]

# order and fresh
rows = [["project", "p", project], ["grant", "g1", grant], ["project", "5", dict(id="5")]]
for name, args in {"present": ["grant", "g1"], "absent": ["grant", "g2"], "number": ["project", 5],
                   "first": ["project", "p"]}.items():
    add(f"order {name}", "order", args, rows=rows)
for name, args in {"now": [CLOCK, 0], "old": [CLOCK - 10, 5], "edge": [CLOCK - 5, 5], "future": [CLOCK + 1, 9],
                   "bool": [True, 2**62], "float": [float(CLOCK), 1], "none": [None, 1], "str": ["1", 1],
                   "age float": [CLOCK - 1, 1.5], "age none": [CLOCK, None]}.items():
    add(f"fresh {name}", "fresh", args)

# grant
for name, (g, ref, purpose, origin, files) in {
    "ok": (grant, "g1", "read", [], KEY),
    "ref not str": (grant, 5, "read", [], KEY),
    "missing": (grant, "g9", "read", [], KEY),
    "project": (dict(grant, project="q"), "g1", "read", [], KEY),
    "disabled": (dict(grant, enabled=False), "g1", "read", [], KEY),
    "expired": (dict(grant, expires=CLOCK), "g1", "read", [], KEY),
    "action": (grant, "g1", "integration:r1", [], KEY),
    "actors": (dict(grant, actors=["agent"]), "g1", "read", [], KEY),
    "ticket": (dict(grant, ticket="t1"), "g1", "read", [], KEY),
    "origin": (grant, "g1", "read", ["https://other"], KEY),
    "origin ok": (grant, "g1", "read", ["https://api.example"], KEY),
    "no file": (grant, "g1", "read", [], {}),
    "group readable": (grant, "g1", "read", [], {"keys/k1": dict(text="secret", mode="640")}),
    "empty file": (grant, "g1", "read", [], {"keys/k1": dict(text="", mode="600")}),
    "symlink": (grant, "g1", "read", [], {"keys/real": dict(text="s", mode="600"), "keys/k1": dict(link="real")}),
    "file escape": (dict(grant, file="../writer.json"), "g1", "read", [], {}),
    "purpose colon": (dict(grant, action="telemetry:x"), "g1", "telemetry:x", [], KEY),
    "missing enabled": ({k: v for k, v in grant.items() if k != "enabled"}, "g1", "read", [], KEY),
}.items():
    add(f"grant {name}", "grant", [project, ref, purpose, {"route": "r1"}, *origin],
        rows=[["grant", "g1", g]], files=files)

# broker_read and _read_verdict
read = dict(project="p", grant_revision=4, project_revision=2, status=200, outcome="success",
            updated=CLOCK - 10)
read_key = digest(["p", "g1"])
for name, (g, r) in {
    "observed": (grant, read), "no url": (dict(grant, url=""), read), "unverified": (grant, None),
    "other project": (grant, dict(read, project="q")), "changed": (grant, dict(read, grant_revision=3)),
    "denied": (grant, dict(read, status=403)), "no grant": (None, read),
}.items():
    rows = ([["grant", "g1", g]] if g else []) + ([["broker_read", read_key, r]] if r else [])
    add(f"broker_read {name}", "broker_read", [project, "g1"], rows=rows, files=KEY)
for name, (r, at) in {
    "ok": (read, CLOCK), "stale": (read, CLOCK + 400), "future": (read, CLOCK - 20),
    "401": (dict(read, status=401), CLOCK), "redirect": (dict(read, outcome="redirect"), CLOCK),
    "302": (dict(read, status=302), CLOCK), "vault": (dict(read, outcome="vault"), CLOCK),
    "failed": (dict(read, outcome="error"), CLOCK), "no status": (dict(read, status=None), CLOCK),
    "500": (dict(read, status=500), CLOCK), "missing status": ({k: v for k, v in read.items() if k != "status"},
                                                               CLOCK),
}.items():
    add(f"read_verdict {name}", "read_verdict", [r, at])

# route_action
route = dict(id="r1", rev=3, project="p", enabled=True, actions=["sync", "intake", "notify"],
             origin="https://hooks", credential="g2", signing="g3", nonproduction=True, cost="zero")
g2 = dict(grant, action="integration:r1")
g3 = dict(grant, action="intake:r1")
base = [["project", "p", project], ["route", "r1", route], ["grant", "g2", g2], ["grant", "g3", g3]]
receipt = ["sync", "r1", dict(id="r1", complete=True, count=3, updated=CLOCK - 5)]
signal = ["signal", "s1", dict(id="s1", route="r1", project="p", rev=1, state="accepted", updated=CLOCK - 5,
                               at=CLOCK - 6)]
effect = ["effect", "e1", dict(id="e1", route="r1", project="p", action="notify", revision=3,
                               state="delivered", updated=CLOCK - 5)]
for name, (r, action, extra) in {
    "sync ok": (route, "sync", [receipt]),
    "sync missing": (route, "sync", []),
    "sync incomplete": (route, "sync", [["sync", "r1", dict(id="r1", complete=False, count=1,
                                                             updated=CLOCK, reason="http_401")]]),
    "relay snapshot": (route, "relay", [receipt]),
    "sync stale": (route, "sync", [["sync", "r1", dict(id="r1", complete=True, count=1, updated=CLOCK - 400)]]),
    "quarantined": (route, "sync", [["sync", "r1", dict(id="r1", complete=True, count=1, updated=CLOCK,
                                                        quarantined=1)]]),
    "notify off": (dict(route, preference="off"), "notify", []),
    "notify ok": (route, "notify", [effect]),
    "notify uncertain": (route, "notify", [effect, ["effect", "e2", dict(effect[2], id="e2", state="uncertain")]]),
    "notify revision": (route, "notify", [["effect", "e1", dict(effect[2], revision=2)]]),
    "notify failed": (route, "notify", [["effect", "e1", dict(effect[2], state="failed",
                                                              reason="CREDENTIAL_SCOPE")]]),
    "intake ok": (route, "intake", [signal]),
    "intake poison": (route, "intake", [["signal", "s1", dict(signal[2], state="poison")]]),
    "intake replay": (route, "intake", [["signal", "s1", dict(signal[2], rev=2)]]),
    "intake stale event": (route, "intake", [["signal", "s1", dict(signal[2], at=CLOCK - 900)]]),
    "deployment": (dict(route, nonproduction=False), "deployment", []),
    "actions cost": (dict(route, cost="paid"), "actions", []),
    "no origin": (dict(route, origin=""), "sync", []),
    "public": (dict(route, auth="public", credential=None), "sync", [receipt]),
    "github": (dict(route, github_app=True), "sync", [["github_app", "r1", dict(enabled=True, rev=1)],
                                                     ["github_status", "r1", dict(available=True,
                                                      binding_revision=1, updated=CLOCK - 4000)]]),
    "github down": (dict(route, github_app=True), "sync", []),
    "credential missing": (dict(route, credential="g9"), "sync", [receipt]),
    "chat": (route, "chat", []),
}.items():
    rows = [*base[:1], ["route", "r1", r], *base[2:], *extra]
    add(f"route_action {name}", "route_action", [project, r, action], rows=rows, files=KEY)
add("route_action changed", "route_action", [project, route, "sync"],
    rows=[*base[:1], receipt, *base[1:]], files=KEY)

# integration
for name, (key, action, r) in {
    "all": ("r1", None, route), "one": ("r1", "sync", route), "missing": ("r9", None, route),
    "other project": ("r1", None, dict(route, project="q")), "disabled": ("r1", None, dict(route, enabled=False)),
    "no actions": ("r1", None, dict(route, actions=[])), "action missing": ("r1", "relay", route),
}.items():
    rows = [*base[:1], ["route", "r1", r], *base[2:], receipt]
    add(f"integration {name}", "integration", [project, key, action], rows=rows, files=KEY)

# worker and automation
w = dict(enabled=True, generation=2, qualified=True, qualification=dict(generation=2, readback=True),
         fingerprint="f", updated=CLOCK - 10)
workers = dict(project, policy=dict(workers=["w2"]))
for name, (p, key, extra) in {
    "local": (project, "local", [system, ["worker", "local", w]]),
    "scope": (project, "w2", [system, ["worker", "w2", w]]),
    "unavailable": (project, "local", [system, ["worker", "local", dict(w, enabled=False)]]),
    "binding": (workers, "w2", [system, ["worker", "w2", w]]),
    "remote": (workers, "w2", [system, ["worker", "w2", w], ["binding", "b1", dict(worker="w2", generation=2,
                                                                                 expires=CLOCK + 5)]]),
    "unqualified": (project, "local", [system, ["worker", "local", dict(w, fingerprint="")]]),
    "stale": (project, "local", [system, ["worker", "local", dict(w, updated=CLOCK - 90000)]]),
    "capacity": (project, "local", [["worker", "local", w], system]),
}.items():
    add(f"worker {name}", "worker", [p, key], rows=extra)
schedule = ["schedule", "scheduler-1", dict(id="scheduler-1", time=CLOCK - 5, stage="success", due=CLOCK + 5)]
for name, extra in {
    "ok": [system, ["worker", "local", w], schedule],
    "manual": [["system", "instance", dict(system[2], autonomous=False)]],
    "paused": [["system", "instance", dict(system[2], paused=True)]],
    "storage": [system, ["health_hold", "storage", dict(pause_rev=2)]],
    "unobserved": [system, ["worker", "local", w]],
    "blocked": [system, ["worker", "local", w], ["schedule", "scheduler-1", dict(schedule[2], blocked="qual")]],
    "failed": [system, ["worker", "local", w], ["schedule", "scheduler-1", dict(schedule[2], stage="failed")]],
    "running": [system, ["worker", "local", w], ["schedule", "scheduler-1", dict(schedule[2], stage="run")]],
    "overdue": [system, ["worker", "local", w], ["schedule", "scheduler-1", dict(schedule[2], stage="run",
                                                                                 due=CLOCK - 1)]],
    "stale": [system, ["worker", "local", w], ["schedule", "scheduler-1", dict(schedule[2], time=CLOCK - 99)],
              ["health_policy", "limits", dict(max_idle=30)]],
}.items():
    add(f"automation {name}", "automation", [project], rows=extra)

# signed_record and readback_scope
signer, signature = b"signer-key", b"signature"
art = {f"artifacts/{hashlib.sha256(b).hexdigest()}": dict(text=b.decode(), mode="600") for b in (signer, signature)}
sref, gref = (hashlib.sha256(b).hexdigest() for b in (signer, signature))
for name, (r, files) in {
    "ok": (dict(signer=sref, signature=gref), art),
    "missing": (dict(signer=sref, signature="0" * 64), art),
    "bad ref": (dict(signer="x", signature=gref), art),
    "no key": (dict(signer=sref), art),
    "corrupt": (dict(signer=sref, signature=gref), {**art, f"artifacts/{gref}": dict(text="other")}),
    "link": (dict(signer=sref, signature=gref), {f"artifacts/{sref}": dict(link="/etc/hosts"),
                                                  f"artifacts/{gref}": dict(text="signature")}),
}.items():
    add(f"signed_record {name}", "signed_record", [r], rows=[], files=files)
add("readback_scope", "readback_scope", [project, dict(active="x"), dict(id="r", n=1)], rows=[system])

# delivery (up to the first call into an unported module) and assess
for name, p in {
    # A project's gaps are a mapping from repository to why it could not be read. A list is
    # malformed: Python fails on it with AttributeError, and Rust does the same.
    "gaps": dict(project, gaps=["x"]),
    "gaps unread": dict(project, gaps={"x": "source_unavailable"}),
    "gaps newer": dict(project, gaps={"x": "needs_a_newer_version"}),
    "remote not list": dict(project, policy=dict(remote_checks={})),
    "check id": dict(project, policy=dict(checks=[dict(id=1)])),
    "required": dict(project, policy=dict(required=[1])),
    "target": dict(project, policy=dict(remote_target=[])),
    "contract": dict(project, policy=dict(checks=[dict(id="unit")])),
    "no policy": {k: v for k, v in project.items() if k != "policy"},
}.items():
    add(f"delivery {name}", "delivery", [p], rows=[system])
for name, (p, need, extra) in {
    "integration": (project, dict(kind="integration", id="r1", action="sync"),
                    [*base, receipt]),
    "intake local": (project, dict(kind="intake"), []),
    "intake tracker": (dict(project, tracker="r1"), dict(kind="intake"), [*base, receipt]),
    "worker": (project, dict(kind="worker", id="local"), [system, ["worker", "local", w]]),
    "automation": (project, dict(kind="automation"), [["system", "instance", dict(system[2], paused=True)]]),
    "delivery": (dict(project, gaps=[1]), dict(kind="delivery"), [system]),
    "delivery unread": (dict(project, gaps={"x": "source_unavailable"}), dict(kind="delivery"), [system]),
    "unsupported": (project, dict(kind="other"), []),
    "no kind": (project, {}, []),
}.items():
    add(f"assess {name}", "assess", [p, need], rows=extra, files=KEY)

cases.write()
