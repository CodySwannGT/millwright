"""Claims for engine-rs/shadow/work/claims.jsonl (#311), on a clock a day after the wall clock
(claims.clock), so leases outlive the wall-clock checks in `claim` and `current`. As in slots.seed.py: Requests build a
factory whose tickets can be claimed, as economy/adaptive.seed.py does: a one-commit repository
outside the home (FILES, only read), a project whose check verifies the acceptance, and an
external profile. Then the drafts are written directly, since only a finished run makes one.

Also a lost attempt, claimed here: its process ended while it waited for another ticket's turn,
with its lease still running, so `current` measures the lease with `ends`. Its ticket is
implementing, so recovery ends it (launch_reconcile) without launching an agent.

Tickets, by title (claims.jsonl quotes their IDs through `status`):
  draft   a finished draft at the attempt limit: only `run` moves it
  fresh   a finished draft with attempts left: a claim turns it back into a session
  spent   the attempt limit with no draft
  wait    the lost attempt's"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "engine"))
from core import Context  # noqa: E402

FILES = Path("/tmp/mw-shadow-work/claims")
NOW = int(os.environ["MW_SHADOW_CLOCK"])
IMAGE = "python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"

shutil.rmtree(FILES, ignore_errors=True)
repo = FILES / "gauge"
repo.mkdir(parents=True, mode=0o700)
os.chmod(FILES.parent, 0o700)
for name in ("level", "draft", "fresh", "spent", "wait"):
    (repo / name).write_text("0\n")
env = dict(os.environ, GIT_AUTHOR_DATE=f"{NOW} +0000", GIT_COMMITTER_DATE=f"{NOW} +0000")
for args in (["init", "-q", "-b", "main"], ["add", "."],
             ["-c", "user.email=a@b", "-c", "user.name=n", "commit", "-qm", "baseline"]):
    subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)

calls = [0]


def call(op, **args):
    calls[0] += 1
    out = subprocess.run(
        [sys.executable, "-I", "-B", root / "engine-rs/shadow/python_entry.py", root / "engine"],
        input=json.dumps(dict(op=op, schema=1, args=args)), capture_output=True, text=True, check=True,
        env=dict(os.environ, MW_SHADOW_SEED=f"claims-{calls[0]}"),
    )
    r = json.loads(out.stdout)
    assert r["ok"], r
    return r["result"]


check = dict(id="positive", cwd="gauge", argv=["python3", "-ISc", "print(1)"], cases=["positive"])
call("project.adopt", id="range", repos={"gauge": str(repo)}, issue_ownership="factory",
     policy=dict(checks=[check]))
call("profile.put", id="short", provider="external", image=IMAGE, authorized=True,
     argv=["python3", "-ISc", "print(1)"], expires=NOW + 1800, model="scale", expected_cost=0.002)
ids = {}
for title in ("draft", "fresh", "spent", "wait"):
    ids[title] = call("ticket.submit", project="range", title=title, profiles=["short"], authorized=True,
                      scope=["gauge/" + title], acceptance=["positive"])["id"]

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
for title, fields in (("draft", dict(tries=4, checkpoint="cp-1", drafted="cp-1")),
                      ("fresh", dict(tries=1, spared=1, checkpoint="cp-2", drafted="cp-2")),
                      ("spent", dict(tries=5, spared=1))):
    t = c.need("ticket", ids[title])
    c.put("ticket", ids[title], dict(t, **fields), t["rev"])
c.put("fixture", "claims", ids, 0)
import work  # noqa: E402

# The lost attempt: a real claim, then its process gone while it waited for another ticket's turn.
s = c.need("system", "instance")
c.put("system", "instance", dict(s, slots=2), s["rev"])
w = c.need("worker", "local")
c.put("worker", "local", dict(w, slots=2), w["rev"])
slot = work.claim(c, dict(ticket=ids["wait"]))
c.put("attempt", slot["id"], dict(slot, automatic=True, driver=4194303, waiting=NOW + 5, waits=[[NOW + 1, NOW + 2]]))
t = c.need("ticket", ids["wait"])
c.put("ticket", ids["wait"], dict(t, state="implementing"), t["rev"])
c.unlock()
c.close()
