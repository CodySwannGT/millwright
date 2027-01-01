"""Synthetic state for engine-rs/shadow/metrics/exchange.jsonl: two projects, the controller's own
observation key (so both twins sign with the same key) and pages signed by synthetic peers, kept
in a `fixture` record that the request file reads back. Written through Python's Context."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, digest  # noqa: E402
import metric_exchange  # noqa: E402
import metrics  # noqa: E402

T = 1767000000
home = Path(os.environ["MW_HOME"]).resolve()
c = Context(home, "seed")
c.put("project", "demo", dict(project="demo", branch="main", policy={}))
c.put("project", "other", dict(project="other", branch="main", policy={}))
key = home / "keys" / "observations.pem"
subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", key], check=True, timeout=5)
key.chmod(0o600)

scratch = Path(tempfile.mkdtemp())
peer = scratch / "peer.pem"
subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", peer], check=True, timeout=5)
public = subprocess.check_output(["openssl", "pkey", "-in", peer, "-pubout"], text=True)


def factory(sequence, prior, at, events, **extra):
    body = dict(schema=1, source="factory", definition=metrics.definition(), project="demo",
                producer="peerA", recipient=c.instance, sequence=sequence, at=at, events=events,
                complete=True, prior=prior, metrics=["attempt.started"])
    body.update(extra)
    return metric_exchange.sign_key(peer, body)


def started(n, at):
    return dict(project="demo", source="controller", metric="attempt.started", id=f"peer-a{n}",
                revision=1, at=at, amount=1, tags=dict(ticket=f"t{n}", role="implementation"))


e1 = factory(1, None, T, [started(1, T - 50), started(2, T - 40)])
e2 = factory(2, digest(e1), T + 5, [started(3, T - 30)])
bad = dict(e1, signature=e2["signature"])
skipped = factory(5, digest(e1), T + 5, [])
foreign = factory(2, digest(e1), T + 5, [], recipient="someone-else")
undeclared = factory(2, digest(e1), T + 5, [dict(started(4, T - 20), metric="ticket.created")])
future = factory(2, digest(e1), T + 100000, [])
extra = factory(2, digest(e1), T + 5, [], note="x")
older = factory(3, digest(e2), T + 1, [])
job = dict(project="demo", metric="ci.job_seconds", id="9001", at=T - 60, amount=42,
           tags=dict(repository="77", run_id="5", attempt="1", job_id="9001", conclusion="success"))
actions = metric_exchange.sign_key(peer, dict(
    schema=1, source="github-actions", project="demo", producer="ciA", sequence=1, at=T, events=[job],
    complete=True, repository_id=77))
wrong_repo = metric_exchange.sign_key(peer, dict(
    schema=1, source="github-actions", project="demo", producer="ciA", sequence=1, at=T,
    events=[dict(job, tags=dict(job["tags"], repository="78"))], complete=True, repository_id=77))
evidence = metric_exchange.sign_key(peer, dict(
    schema=1, source="evidence", project="demo", producer="obs", sequence=1, at=T, events=[],
    complete=True, recipient=c.instance, prior=None))
c.put("fixture", "exchange", dict(
    public=public, e1=e1, e2=e2, bad=bad, skipped=skipped, foreign=foreign, undeclared=undeclared,
    future=future, extra=extra, older=older, actions=actions, wrong_repo=wrong_repo, evidence=evidence,
    share_key=digest(["demo", "client1"]),
    unsigned=dict(payload=e1["payload"], signature="!" * 86 + "=="),
    short=dict(payload=e1["payload"], signature=e1["signature"][:-4])))
c.commit()
c.unlock()
c.close()
shutil.rmtree(scratch)
