"""Signed local releases for engine-rs/shadow/delivery/recovery.jsonl: `release.rollback` withdraws
an active release with no predecessor, resumes a paired withdrawal and restores a progressive
release's clock, and `release.cancel_unsent` refuses before any target read. Every target is local
and no release names a predecessor to reinstall or a container, so no request writes outside the
home, starts a container or reaches a network.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, digest  # noqa: E402
import delivery  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
c = Context(home, "seed")
NOW = 1767000000
artifact = c.blob(b"synthetic application archive")
base = dict(branch="main", repos={}, mirrors={}, dependencies={}, gaps=[], inventory={}, managed=False)
ROLLOUT = dict(rollback_objective_seconds=600, post_deploy=[])


def signed(project, state, ticket, previous=None, **extra):
    policy = c.need("project", project)["policy"]
    manifest = dict(version="1.0." + ticket[-1], date="2026-05-01", changes=[], previous=previous, ticket=ticket,
                    artifact=artifact, evidence=[], policy=digest(policy), run="run-" + ticket)
    manifest.update(extra.pop("manifest", {}))
    rid = digest(manifest)
    row = dict(project=project, state=state, manifest=manifest, created=NOW, canary=False,
               stages=["development"], container=None)
    row.update(extra, **delivery.sign(c, manifest))
    c.put("release", rid, row)
    return rid


def ticket(tid, project, **extra):
    c.put("ticket", tid, dict(dict(project=project, state="completed", acceptance=["works"], role="worker"), **extra))


# An active release with nothing before it, and the tickets it delivered.
c.put("project", "solo", dict(base, project="solo", policy={}))
ticket("t-s1", "solo")
r_solo = signed("solo", "active", "t-s1")
ticket("t-s1", "solo", release=r_solo)
ticket("t-s2", "solo", release=r_solo, state="observing")
ticket("t-s3", "solo", release="another", state="completed")
c.put("deployment", "solo", dict(active=r_solo, pending=None, sequence=1))

# A progressive release: rollback starts its restoration clock first.
c.put("project", "steady", dict(base, project="steady", policy={}))
ticket("t-p1", "steady")
r_steady = signed("steady", "active", "t-p1", manifest=dict(rollout=ROLLOUT))
c.put("deployment", "steady", dict(active=r_steady, pending=None, sequence=1))

# A paired withdrawal interrupted after both releases were fenced.
c.put("project", "pair", dict(base, project="pair", policy={}))
ticket("t-a", "pair")
ticket("t-b", "pair", state="observing")
r_active = signed("pair", "withdrawing", "t-a", manifest=dict(rollout=ROLLOUT))
r_pending = signed("pair", "withdrawing", "t-b", previous=r_active, manifest=dict(rollout=ROLLOUT))
clock = dict(start=NOW - 30, reason="regression", objective_seconds=600)
for rid, other, prior in ((r_active, r_pending, "active"), (r_pending, r_active, "canary")):
    r = c.need("release", rid)
    c.put("release", rid, dict(r, restoring=dict(clock, paired=other, prior_state=prior)), r["rev"])
ticket("t-a", "pair", release=r_active)
ticket("t-b", "pair", release=r_pending, state="observing")
c.put("deployment", "pair", dict(active=r_active, pending=r_pending, sequence=2))

# A paired withdrawal whose partner is not fenced.
c.put("project", "half", dict(base, project="half", policy={}))
ticket("t-h", "half")
r_half = signed("half", "withdrawing", "t-h", manifest=dict(rollout=ROLLOUT))
r_other = signed("half", "canary", "t-h", previous=r_half, manifest=dict(rollout=ROLLOUT, date="2026-05-02"))
c.put("deployment", "half", dict(active=r_half, pending=r_other, sequence=2))

# An installing canary release for release.cancel_unsent's refusals.
remote = {"origin": "https://example.invalid", "credential": "cred-1"}
c.put("project", "far", dict(base, project="far", policy={"remote_target": remote}))
ticket("t-f", "far", state="suspended", cause="predecessor_unconfirmed", candidate="cand-f", last_attempt="a-f")
c.put("candidate", "cand-f", dict(project="far", ticket="t-f", attempt="a-f", pins={}, bases={}, changed={}))
c.put("attempt", "a-f", dict(ticket="t-f", state="suspended", reason="predecessor_unconfirmed"))
r_far = signed("far", "installing", "t-f", manifest=dict(rollout=ROLLOUT, candidate="cand-f", deployment=1),
               canary=True, install_refusal={"reason": "deployment_uncertain"})
r = c.need("release", r_far)
c.put("release", r_far, dict(r, stages=["development", "staging"]), r["rev"])
c.put("deployment", "far", dict(active=None, pending=r_far, sequence=1))
print(r_solo, r_steady, r_active, r_pending, r_half, r_far)
c.unlock()
c.close()
