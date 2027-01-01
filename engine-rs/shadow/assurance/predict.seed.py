"""The module seed, then sealed check predictions and their trials for predict.jsonl
(check.predict and check.calibration, which assurance hands to check_placement)."""
import os
import runpy
import sys
from pathlib import Path

runpy.run_path(str(Path(__file__).with_name("seed.py")), run_name="__main__")
sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed-predict")
base = dict(branch="main", repos={}, mirrors={}, dependencies={})
c.put("project", "calib", dict(base, policy=dict(checks=[{"id": "unit"}, {"id": "lint"}])))
c.put("project", "quiet", dict(base, policy=dict(checks=[{"id": "unit"}])))
pins = {"app": "a" * 40}


def forecast(mode, risk, uncertainty, seconds):
    return dict(mode=mode, risk=risk, uncertainty=uncertainty, seconds=seconds)


def prediction(cid, choices, effective, live, tier=None, actor="owner"):
    checks = {rule: dict(live=live.get(rule, "blocking"), allowed=["blocking", "periodic"], command="d",
                         reasons=["default_blocking"]) for rule in choices}
    c.put("check_prediction", cid, dict(project="calib", project_revision=1, ticket="t-demo", attempt="a-" + cid,
                                        candidate=cid, pins=pins, tree=None, key="k-" + cid, profile="p",
                                        checks=checks, impact="known", risk="low", tier=tier, approval=None,
                                        mode="shadow", version=1, scope="s-" + cid, choices=choices,
                                        effective=effective, actor=actor, role="owner", recorded=1))
    c.put("candidate", cid, dict(project="calib", attempt="a-" + cid, pins=pins))


# Measured through a proof: one cached pass, one failure with a broken log reference.
prediction("cp-1", {"unit": forecast("blocking", 0.2, 0.1, 30), "lint": forecast("periodic", 0.6, 0.3, 12)},
           {"unit": "blocking", "lint": "blocking"}, {}, tier="product")
c.put("prediction_trial", "cp-1", dict(project="calib", scope="s-cp-1", run="run-1", state="matched"))
c.put("verification", "run-1", dict(state="failed", candidate="cp-1", key="k-cp-1", verifier=c.instance,
                                    project="calib", passed=False, manifest={"artifact": "x"},
                                    tests=[dict(rule="unit", cached=True), dict(rule="lint", state="failed", rc=1,
                                                                                log_ref="missing")]))
c.put("proof", "run-1", dict(project="calib"))
c.put("proof", "run-2", dict(project="calib"))
# Never observed, and superseded by a retry.
prediction("cp-2", {"unit": forecast("periodic", 0.05, 0.5, 40)}, {"unit": "periodic"}, {"unit": "periodic"})
prediction("cp-3", {"lint": forecast("blocking", 0.0, 0.0, 5)}, {"lint": "blocking"}, {})
c.put("prediction_trial", "cp-3", dict(project="calib", scope="s-cp-3", run="run-2", state="superseded"))
# An interrupted proof, and one bound to another key.
prediction("cp-4", {"unit": forecast("blocking", 1, 0.2, 10)}, {"unit": "blocking"}, {})
c.put("prediction_trial", "cp-4", dict(project="calib", scope="s-cp-4", run="run-4", state="matched"))
c.put("verification", "run-4", dict(state="interrupted", candidate="cp-4", key="k-cp-4", project="calib"))
prediction("cp-5", {"unit": forecast("blocking", 0.3, 0.2, 10)}, {"unit": "blocking"}, {})
c.put("prediction_trial", "cp-5", dict(project="calib", scope="s-cp-5", run="run-5", state="matched"))
c.put("verification", "run-5", dict(state="passed", candidate="cp-5", key="other", verifier=c.instance,
                                    project="calib", passed=True))
c.put("release", "rel-c", dict(project="calib", state="active", manifest=dict(run="run-1")))
c.put("escape", "esc-c", dict(project="calib", release="rel-c", check="lint", state="open"))
# A proof that matches its trial, signed release and recorded evidence: a blocking pass, a
# post-deploy failure and a periodic pass, each read from its own record.
log = c.blob(b"retained check log")
prediction("cp-7", {"unit": forecast("blocking", 0.1, 0.1, 5), "lint": forecast("periodic", 0.4, 0.2, 9),
                    "e2e": forecast("periodic", 0.02, 0.3, 60)},
           {"unit": "blocking", "lint": "post_deploy", "e2e": "periodic"},
           {"unit": "blocking", "lint": "post_deploy", "e2e": "periodic"}, tier="product")
c.put("prediction_trial", "cp-7", dict(project="calib", scope="s-cp-7", run="run-7", state="matched"))
signed = dict(candidate="cp-7", project="calib", ticket="t-demo", pins=pins, artifact="art-7")
c.put("verification", "run-7", dict(state="passed", passed=True, candidate="cp-7", key="k-cp-7", verifier=c.instance,
                                    project="calib", ticket="t-demo", run="run-7", manifest=signed, evidence=[log],
                                    tests=[dict(rule="unit", state="passed", rc=0, observed=3, missing=[],
                                                elapsed=4, log_ref=log)]))
c.put("release", "rel-7", dict(project="calib", state="active", manifest=dict(signed, run="run-7",
                                                                             verifier=c.instance)))
c.put("post_deploy", "rel-7", dict(project="calib", artifact="art-7", runs=[
    dict(rule="lint", state="failed", rc=1, release="rel-7", artifact="art-7", log_ref=log,
         evidence=dict(elapsed=3))]))
c.put("assurance_trace", "tr-7", dict(project="calib", check="e2e", revision=1, state="finished", started=1,
                                      runs=[dict(release="rel-7", pins=pins, state="passed", rc=0, log_ref=log,
                                                 evidence=dict(observed=1, missing=[], elapsed=20))]))
# The same proof shape bound to another ticket: superseded.
prediction("cp-8", {"unit": forecast("blocking", 0.1, 0.1, 5)}, {"unit": "blocking"}, {})
c.put("prediction_trial", "cp-8", dict(project="calib", scope="s-cp-8", run="run-8", state="matched"))
c.put("verification", "run-8", dict(state="passed", passed=True, candidate="cp-8", key="k-cp-8", verifier=c.instance,
                                    project="calib", ticket="t-other", run="run-8", evidence=[log],
                                    manifest=dict(signed, candidate="cp-8"), tests=[]))
# A prediction sealed by someone else, for the sealed replies.
prediction("cp-6", {"unit": forecast("blocking", 0.3, 0.2, 10)}, {"unit": "blocking"}, {}, actor="other")
c.unlock()
