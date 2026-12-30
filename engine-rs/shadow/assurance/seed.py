"""Synthetic projects, releases, deferrals, escapes and traces for engine-rs/shadow/assurance/*.jsonl.
No request runs a check: every trace here is superseded, leased elsewhere or not stepped."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, digest  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
base = dict(branch="main", repos={}, mirrors={}, dependencies={})
checks = [{"id": "unit"}, {"id": "lint"}, {"id": "e2e"}, {"id": "smoke", "components": ["web"]},
          {"id": "bound"}, {"id": "noted"}, "not-a-check", {"name": "no id"}]
policy = dict(checks=checks, required=["lint"], review={"bindings": {"r1": ["bound"]}},
              note_contracts={"n1": {"checks": ["noted"]}, "n2": "ignored"}, product=True, timeout=120)
c.put("project", "demo", dict(base, policy=policy))
c.put("project", "prog", dict(base, policy=dict(checks=[{"id": "unit"}, {"id": "smoke"}],
                                                required=["millwright.progressive"])))
c.put("project", "reserved", dict(base, policy=dict(checks=[{"id": "millwright.progressive"}],
                                                    required=["millwright.progressive"])))
c.put("project", "bare", dict(base, policy={}))
c.put("project", "weird", dict(base, policy=dict(checks="abc", product=True, required=5)))
c.put("project", "substr", dict(base, policy=dict(checks=[{"id": "unit"}], required="xunitx")))
c.put("project", "badreview", dict(base, policy=dict(checks=[{"id": "unit"}], review={"bindings": ["unit"]})))
c.put("project", "busy", dict(base, policy=dict(checks=[{"id": "unit"}])))
c.put("project", "tp", dict(base, policy=dict(checks=[{"id": "unit"}, {"id": "lint"}], timeout=True)))
c.put("project", "busyp", dict(base, policy=dict(checks=[{"id": "unit"}])))
c.put("project", "broken", dict(base, policy=dict(checks=[{"id": "unit"}])))
c.put("project", "stale", dict(base, policy=dict(checks=[{"id": "unit"}])))
c.put("ticket", "t-demo", dict(project="demo", state="ready", risk="low"))
c.put("ticket", "t-bare", dict(project="bare", state="ready"))


def release(rid, project, state, deployment, pins, created, **extra):
    manifest = dict(deployment=deployment, pins=pins, version=f"{deployment}.0", candidate="c-" + rid,
                    ticket="t-demo", **extra.pop("manifest", {}))
    c.put("release", rid, dict(project=project, state=state, created=created, manifest=manifest, **extra))


release("r0", "demo", "retired", 0, {"app": "bbb"}, 1766900000)
release("r1", "demo", "retired", 1, {"app": "aaa"}, 1766910000)
release("r2", "demo", "active", 2, {"app": "bbb"}, 1766920000, manifest=dict(run="v2"))
release("r3", "demo", "withdrawn", 3, {"app": "ccc"}, 1766930000, receipt="rcpt")
release("r4", "demo", "failed", 4, {"app": "ddd"}, 1766940000)
release("rb2", "busy", "installing", 2, {"app": "bbb"}, 1766910000)
release("r5", "demo", "withdrawn", 5, {"app": "eee"}, 1766950000)
release("rb", "busy", "canary", 1, {"app": "aaa"}, 1766900000)
release("tr1", "tp", "active", 1, {"app": "aaa"}, 1766900000)
release("tr2", "busyp", "active", 1, {"app": "aaa"}, 1766900000)
c.put("deployment", "demo", dict(active="r2"))
c.put("deployment", "tp", dict(active="tr1"))
c.put("deployment", "busyp", dict(active="tr2"))
c.put("deployment", "prog", dict(active=None))
c.put("verification", "v2", dict(tests=[{"rule": "unit", "state": "passed"}, {"rule": "lint", "state": "failed"}]))
c.put("schema", "m1", dict(project="demo", phase="expand", read=1))


def deferral(release_id, check, pins, recorded, state="outstanding", **extra):
    key = digest([release_id, check])[:32]
    c.put("deferral", key, dict(project=extra.pop("project", "demo"), release=release_id, check=check,
                                pins=pins, version="x", recorded=recorded, ticket="t-demo", risk="low",
                                classes=[], paths=["app/src/a.py"], state=state,
                                mode=extra.pop("mode", "periodic"), **extra))


deferral("r0", "unit", {"app": "bbb"}, 1766990000)               # verified by r2's run
deferral("r1", "e2e", {"app": "aaa"}, 1766991000)                # outstanding
deferral("r2", "e2e", {"app": "bbb"}, 1766992000)                # outstanding
deferral("r3", "unit", {"app": "ccc"}, 1766993000, "escaped", escape="esc1")
deferral("r5", "lint", {"app": "eee"}, 1766994000, "escaped", escape="esc2")   # cleared escape
deferral("r4", "e2e", {"app": "ddd"}, 1766995000)                # unexposed (failed)
deferral("rb2", "unit", {"app": "bbb"}, 1766995000, project="busy")  # pending (installing)
deferral("r-gone", "e2e", {"app": "zzz"}, 1766996000)            # unexposed
deferral("r1", "smoke", {"app": "aaa"}, 1766997000, mode="post_deploy")
c.put("escape", "esc1", dict(project="demo", check="unit", release="r3", version="3.0", recorded=1766993500,
                             state="open", ticket="t-demo", incident="inc1", risk="low", classes=["auth"]))
c.put("escape", "esc2", dict(project="demo", check="lint", release="r5", version="5.0", recorded=1766994500,
                             state="cleared"))
c.put("escape", "esc0", dict(project="demo", check="e2e", release="r1", recorded=1766992500))
c.put("assurance_ratchet", "esc1", dict(project="demo", escape="esc1", check="unit", release="r3",
                                        paths=["app/src/auth.py"], classes=["auth"], state="active",
                                        created=1766993500))
c.put("assurance_ratchet", "esc2", dict(project="demo", escape="esc2", check="lint", release="r5",
                                        paths=[], classes=[], state="cleared", created=1766994500))
c.put("assurance", "broken", dict(project="broken", settings={"tier": "bogus"}))
c.put("assurance", "stale", dict(project="stale", settings={"tier": "regulated"},
                                 approval=dict(digest="x", settings="y", placed="z")))
# Traces on tp: one not current (superseded when stepped), one leased by another holder (a busy
# project; since #230 an expired lease is taken over and measured, which no fixture here can run),
# one for an unregistered check.
trace = dict(project="tp", check="unit", state="running", active="tr0", revision=1, deferrals=[], chain=["tr0"],
             baseline=None, phase="active", rolled_back=[], lo=0, hi=0, runs=[], started=1766999000,
             cadence_mark=None, lease=None)
c.put("assurance_trace", "trace-a", trace)
c.put("assurance_trace", "trace-b", dict(trace, check="lint", active="tr1", revision={"project": 1, "format": 2},
                                         started=1766999001, cadence_mark=1766000000,
                                         lease={"holder": "someone", "expires": 1867000000}))
c.put("assurance_trace", "trace-c", dict(trace, check="gone", active="tr1", revision={"project": 1, "format": 2},
                                         started=1766999002))
c.put("assurance_trace", "trace-done", dict(trace, state="finished"))
c.put("assurance_watch", "tp", dict(checks={"unit": 1766000000, "lint": 1766000001}))
c.put("assurance_trace", "trace-busy", dict(trace, project="busyp", active="tr2",
                                            lease={"holder": "other", "expires": 1867000000}))
c.unlock()
c.close()
