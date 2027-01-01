"""Synthetic projects, tickets and proofs for engine-rs/shadow/execution/*.jsonl. Every path is
refused before a provider could start: no container, VM or process runs."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
base = dict(branch="main", repos={}, mirrors={}, dependencies={})
c.put("project", "demo", dict(base, project="demo", policy={}))
c.put("project", "badexec", dict(base, project="badexec", policy={"execution": {"providers": ["bogus"]}}))
c.put("project", "badreq", dict(base, project="badreq", policy={"execution": {"requires": ["docker"]}}))
c.put("project", "badtimeout", dict(base, project="badtimeout", policy={"timeout": 0}))
c.put("project", "texttimeout", dict(base, project="texttimeout", policy={"timeout": "90"}))
c.put("ticket", "t-demo", dict(project="demo", state="ready", version=1))
c.put("ticket", "t-badexec", dict(project="badexec", state="ready", version=1))
c.put("ticket", "t-ticketexec", dict(project="demo", state="ready", version=1,
                                     execution={"providers": ["docker"]}))
c.put("ticket", "t-orphan", dict(project="vanished", state="ready", version=1))
s = c.need("system", "instance")["uuid"]
decision = dict(scope="local_checks", project="badexec", ticket="t-badexec", selected="docker")
proof = dict(project="badexec", ticket="t-badexec", passed=True, verifier=s, state="passed", run="v1",
             plan={"execution": decision}, manifest={"artifact": "a" * 64}, evidence=["a" * 64])
c.put("proof", "p-badexec", proof)
c.put("proof", "p-orphan", dict(proof, plan={"execution": dict(decision, project="vanished")}))
c.put("proof", "p-failed", dict(proof, passed=False))
c.put("proof", "p-other", dict(proof, verifier="someone-else"))
c.put("proof", "p-noplan", dict(proof, plan={}))
c.put("proof", "p-pending", dict(proof, state="pending"))
c.unlock()
c.close()
