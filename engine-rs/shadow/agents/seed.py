"""Synthetic attempts, workspaces, environments and lessons for engine-rs/shadow/agents/*.jsonl.
Workspace paths point at directories that do not exist, so no file is read or copied."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
img = "registry.example/agent@sha256:" + "a" * 64
c.put("profile", "resumable", dict(provider="claude", authorized=True, expires=1999999999, image=img,
                                   identity="me", volume="vol-1", enabled=True))
c.put("profile", "lapsed", dict(provider="claude", authorized=True, expires=1000, image=img, enabled=True))
c.put("profile", "unsigned", dict(provider="claude", authorized=False, expires=1999999999, image=img))
c.put("profile", "metered", dict(provider="codex", authorized=True, expires=1999999999, image=img,
                                 metered=True, volume=None))
c.put("profile", "external", dict(provider="external", authorized=True, expires=1999999999, image=img,
                                  argv=["tool"]))
c.put("attempt", "att-1", dict(ticket="T-1", state="finished", session="sess-1",
                               route=dict(profile="resumable", profile_revision=1)))
c.put("attempt", "att-2", dict(ticket="T-2", state="active", session="sess-2",
                               route=dict(profile="resumable", profile_revision=1)))
c.put("attempt", "att-3", dict(ticket="T-1", state="finished", session="sess-3",
                               route=dict(profile="other", profile_revision=1)))
c.put("workspace", "att-1", dict(ticket="T-1", paths={"app": "/nonexistent-mw-fixture/ws1"}, removed=True))
c.put("workspace", "att-2", dict(ticket="T-2", paths={"app": "/nonexistent-mw-fixture/ws2"}, candidate="cand-2"))
c.put("workspace", "att-3", dict(ticket="T-1", paths={}))
c.put("proof", "cand-2", dict(run="run-2", passed=True))
c.put("candidate", "cand-1", dict(attempt="att-1", ticket="T-1"))
c.put("candidate", "cand-2", dict(attempt="att-2", ticket="T-2"))
c.put("environment", "env-1", dict(state="ready", candidate="cand-1", generation=3))
c.put("environment", "env-2", dict(state="ready", candidate="cand-2", generation=1))
c.put("environment", "env-3", dict(state="stopped", candidate="cand-2", generation=1))
c.put("lesson", "les-1", dict(profile="resumable", due=0, active=False, decision="kept", assessment={"a": 1}))
c.put("lesson", "les-2", dict(profile="other", due=0, active=False, decision="kept", assessment={}))
c.unlock()
c.close()
