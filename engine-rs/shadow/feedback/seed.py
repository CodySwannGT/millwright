"""Synthetic projects, profiles, tickets, reservations and usage for engine-rs/shadow/feedback/*.jsonl.
Nothing here starts a process or reads a repository."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
base = dict(branch="main", repos={}, mirrors={}, dependencies={}, policy={})
for name in ("demo", "other", "empty"):
    c.put("project", name, dict(base, project=name))

c.put("profile", "fast", dict(model="m-fast", effort="high", provider="claude", enabled=True))
c.put("profile", "slow", dict(model="m-slow", provider="codex", enabled=True))
c.put("profile", "bare", dict(provider="offline", enabled=True))

pricing = {"m-fast": {"input": 3, "output": 15, "read": 0.3, "write": 3.75}, "claude-x": {"input": 1, "output": 2}}
forecast = dict(pricing=pricing, tokens={"input": 1000, "output": 100})

# Planning: tickets before their first claim.
c.put("ticket", "t-new", dict(project="demo", state="submitted", tries=0, title="New", profiles=["fast", "slow", "ghost"],
                              forecast=forecast, role="implementation"))
c.put("ticket", "t-refined", dict(project="demo", state="refined", tries=0, title="Refined", profile="slow",
                                  version=3, forecast=forecast, frozen=dict(pricing={"claude-x": {"input": 5}})))
c.put("ticket", "t-review", dict(project="demo", state="submitted", tries=0, title="Review", review_target="pr-1", profile="fast",
                                 forecast=forecast))
c.put("ticket", "t-tried", dict(project="demo", state="submitted", tries=1, title="Tried", forecast=forecast))
c.put("ticket", "t-ready", dict(project="demo", state="ready", tries=0, title="Ready", forecast=forecast))
c.put("ticket", "t-meter", dict(project="demo", state="ready", tries=0, title="Metered", forecast=forecast))
c.put("ticket", "t-notries", dict(project="demo", state="submitted", title="No tries", forecast=forecast))
c.put("effort", "t-meter", dict(ticket="t-meter"))
c.put("active_meter", "b" * 64, dict(stream="b" * 64))
# A worker session the factory metered itself: its stream digest is sha256("codex/s-native").
c.put("attempt", "w-1", dict(ticket="t-new", session="s-native"))
c.put("attempt", "w-2", dict(ticket="t-new", session=7))


def reservation(rid, ticket, **changes):
    r = dict(project="demo", ticket=ticket, profile="fast", profile_revision=1, ticket_revision=1,
             at=1766990000, comparable="cmp", stratum="s", debit=dict(seconds=10, cash=0, quota=1),
             forecast=forecast, coverage="reported", usage={"input": 120, "output": 40}, equivalent=0.5,
             settings={"model": {"status": "confirmed"}, "effort": {"status": "confirmed"}},
             prediction=dict(profile="fast", profile_revision=1, probability=0.8, model="m-fast",
                             tokens={"input": 100, "output": 50}))
    r.update(changes)
    c.put("reservation", rid, r)


def done(tid, **changes):
    t = dict(project="demo", state="completed", tries=1, title=tid, role="implementation", rev=1)
    t.update(changes)
    c.put("ticket", tid, t)


done("t-a")
reservation("r-a", "t-a")
done("t-b", tries=2)
reservation("r-b1", "t-b", prediction=dict(profile="fast", profile_revision=1, probability=0.6,
                                           tokens={"input": 300, "output": 10}))
reservation("r-b2", "t-b", ticket_revision=2, profile="slow", equivalent=0.25, usage={"input": 7, "output": 3})
done("t-c")
reservation("r-c", "t-c", prediction=dict(profile="fast", profile_revision=1, probability=1,
                                          tokens={"input": 100, "output": 50}))
c.put("correction", "t-c", dict(project="demo"))
done("t-d", state="ready")
reservation("r-d", "t-d")
done("t-e")
reservation("r-e", "t-e", prediction=None, settings={})
done("t-f")
reservation("r-f", "t-f", prediction=dict(profile="slow", profile_revision=1, probability=0.5,
                                          tokens={"input": 1, "output": 1}))
done("t-g")
reservation("r-g", "t-g", settings={"model": {"status": "requested"}})
done("t-h", review_target="pr-h", review_handoff=dict(attempt="r-h"))
reservation("r-h", "t-h", prediction=dict(profile="fast", profile_revision=1, probability=0.9, endpoint="review",
                                          tokens={"input": 100, "output": 50}))
done("t-i", review_target="pr-i", review_submission="sub-1")
reservation("r-i", "t-i", prediction=dict(profile="fast", profile_revision=1, probability=0.9, endpoint="review",
                                          tokens={"input": 100, "output": 50}))
done("t-j", review_target="pr-j", state="cancelled")
reservation("r-j", "t-j", prediction=dict(profile="fast", profile_revision=1, probability=0.25, endpoint="review",
                                          tokens={"input": 100, "output": 50}))
done("t-k")
reservation("r-k", "t-k", coverage="partial", unpriced=True)
reservation("r-k0", "t-k", ticket_revision=0, at=1766999999, coverage="reported")
done("t-l", state="suspended", tries=3)
reservation("r-l", "t-l", unused_claim=True, ticket_revision=1, at=1766990001)
done("t-m", state="rejected", role="evaluation")
reservation("r-m", "t-m")
done("t-n", state="completed", tries=0)
done("t-o", state="ready", review_handoff=dict(attempt="r-o"), tries=1)
reservation("r-o", "t-o", settings={"model": {"status": "confirmed"}}, unpriced=True)
done("t-x", project="other")
reservation("r-x", "t-x", project="other")

# External intervals: one reported, one from a worker's own session (excluded from reports).
c.put("external_usage", "e-1", dict(ticket="t-a", stream="c" * 64, stage="review", model="claude-x",
                                    start={"input": 0, "output": 0}, end={"input": 10, "output": 5},
                                    project="demo", tokens={"input": 10, "output": 5}, api_equivalent=2.5e-05))
c.put("external_usage", "e-2", dict(ticket="t-b", stream="d" * 64, stage="plan", model="other",
                                    start={"input": 0, "output": 0}, end={"input": 4, "output": 1},
                                    project="demo", tokens={"input": 4, "output": 1}, api_equivalent=None))
import hashlib  # noqa: E402
native = hashlib.sha256(b"codex/s-native").hexdigest()
c.put("external_usage", "e-3", dict(ticket="t-c", stream=native, stage="plan", model="other",
                                    start={"input": 0, "output": 0}, end={"input": 9, "output": 9},
                                    project="demo", tokens={"input": 9, "output": 9}, api_equivalent=1))
c.put("handoff", "h-1", dict(ticket="t-a", project="demo", kind="next", summary="s", evidence=["x"],
                             session="s", revision=1, version=0, share=True))
c.unlock()
c.close()
