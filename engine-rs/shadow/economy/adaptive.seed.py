"""Adaptive routing for engine-rs/shadow/economy/adaptive.jsonl: `explain` reaches `economy.reserve`
with each shape of the adaptive branch (`len({(preference, metered)}) == 1`, then
`economy_routes.adjustments`). Requests build the factory where they can, so its records have the
shapes the operations write: a one-commit repository outside the home (FILES, only read), a project
whose check verifies the acceptance, external profiles, and an adaptive cost policy. Two records no
request can make are then written directly: a metered profile (profile.put requires a provider
credential for one) and a ticket that has already been tried.

Tickets, by title (their IDs follow from the fixed seeds, and adaptive.jsonl quotes them):
  pair      short and steady, never tried: two eligible profiles of one kind
  tried     the same profiles, tries=1
  solo      short alone: one eligible profile
  mixed     short and the metered profile: two kinds"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "engine"))
from core import Context  # noqa: E402

FILES = Path("/tmp/mw-shadow-economy/adaptive")
NOW = int(os.environ["MW_SHADOW_CLOCK"])
IMAGE = "python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"

shutil.rmtree(FILES, ignore_errors=True)
repo = FILES / "gauge"
repo.mkdir(parents=True, mode=0o700)
os.chmod(FILES.parent, 0o700)
(repo / "level").write_text("0\n")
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
        env=dict(os.environ, MW_SHADOW_SEED=f"adaptive-{calls[0]}"),
    )
    r = json.loads(out.stdout)
    assert r["ok"], r
    return r["result"]


check = dict(id="positive", cwd="gauge", argv=["python3", "-ISc", "print(1)"], cases=["positive"])
call("project.adopt", id="range", repos={"gauge": str(repo)}, issue_ownership="factory",
     policy=dict(checks=[check]))
for name in ("short", "steady"):
    call("profile.put", id=name, provider="external", image=IMAGE, authorized=True,
         argv=["python3", "-ISc", "print(1)"], expires=NOW + 1800, model="scale", expected_cost=0.002)
# The factory ceiling on cash is 0 unless set, which would also exclude the metered profile.
call("cost.policy", id="factory", limits=dict(cash=5))
call("cost.policy", id="range", mode="adaptive", limits=dict(cash=5),
     prices=dict(scale=dict(input=8, output=4, date="2026-01-01", source="fixture")))
ids = {}
for title, profiles in (("pair", ["short", "steady"]), ("tried", ["short", "steady"]),
                        ("solo", ["short"]), ("mixed", ["short", "meter"])):
    # A ticket's own cash budget is 0 unless set; the metered profile needs some.
    budget = dict(cash=5) if title == "mixed" else {}
    ids[title] = call("ticket.submit", project="range", title=title, profiles=profiles, authorized=True,
                      scope=["gauge/level"], acceptance=["positive"], **({"budget": budget} if budget else {}))["id"]

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
steady = c.need("profile", "steady")
c.put("profile", "meter", dict(steady, id="meter", provider="claude", metered=True, enforced_cash=1,
                               hard_cap_reference="cap-1", credential="meter-key"), 0)
tried = c.need("ticket", ids["tried"])
c.put("ticket", ids["tried"], dict(tried, tries=1), tried["rev"])
c.put("fixture", "adaptive", ids, 0)
c.unlock()
c.close()
