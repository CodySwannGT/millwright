"""A release-request ticket with a current lease and its pinned candidate, for
engine-rs/shadow/delivery/flow.jsonl: `check.plan`, `release.history` and `check.baseline` succeed
without Docker or network, and `release.request` reaches the approved archive. waiting/request.jsonl
reuses this state for the cached `check.run`, `git.prepare` and a second `release.request`.

The mirror lives beside the home: both twins read the same path and no request writes it. The
seed sets each lease far beyond any wall-clock time a run can see (`work.current` reads
`time.time()`), records a verified upstream observation of the mirror itself, and stores a passing
proof and an independent baseline measurement built with Python's own helpers, so each request
reaches the code behind them and its answer stays deterministic.
"""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, digest  # noqa: E402
import delivery  # noqa: E402
import delivery_baseline  # noqa: E402
import execution  # noqa: E402
import knowledge  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
c = Context(home, "seed")
NOW = 1767000000
LEASE = 4102444800  # 2100-01-01

mirror = home.parent / "flow-mirrors" / "app"
mirror.mkdir(parents=True, exist_ok=True)
env = dict(PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
           GIT_AUTHOR_DATE="@1767000000 +0000", GIT_COMMITTER_DATE="@1767000000 +0000",
           GIT_AUTHOR_NAME="Seed", GIT_AUTHOR_EMAIL="seed@localhost",
           GIT_COMMITTER_NAME="Seed", GIT_COMMITTER_EMAIL="seed@localhost")


def git(*args):
    return subprocess.run(["git", "-C", str(mirror), *args], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()


git("init", "-q", "-b", "main")
(mirror / "README.md").write_text("Flow fixture.\n")
git("add", "-A")
git("commit", "-q", "-m", "start")
first = git("rev-parse", "HEAD")
(mirror / "app.js").write_text("export const answer = 42;\n")
git("add", "-A")
git("commit", "-q", "-m", "answer")
head = git("rev-parse", "HEAD")

base = dict(branch="main", repos={}, dependencies={}, gaps=[], managed=False)
checks = [{"id": "unit", "argv": ["node", "--test"]}]
c.put("project", "flow", dict(base, project="flow", mirrors={"app": str(mirror)},
                              inventory={"app": {"head": first}}, policy=dict(checks=checks)))
# The same sources with a formatting finding: `check.baseline` records it without running checks.
dirty = home.parent / "flow-mirrors" / "dirty"
dirty.mkdir(parents=True, exist_ok=True)
subprocess.run(["git", "-C", str(dirty), "init", "-q", "-b", "main"], check=True, env=env)
(dirty / "app.js").write_text("export const answer = 42;  \n")
subprocess.run(["git", "-C", str(dirty), "add", "-A"], check=True, env=env)
subprocess.run(["git", "-C", str(dirty), "commit", "-q", "-m", "dirty"], check=True, env=env)
c.put("project", "dirty", dict(base, project="dirty", mirrors={"app": str(dirty)}, inventory={},
                               policy=dict(checks=checks)))
c.put("project", "unchecked", dict(base, project="unchecked", mirrors={"app": str(mirror)}, inventory={},
                                   policy={}))

# The mirror is its own verified upstream: a fetch remote and the observation it would record.
p = c.need("project", "flow")
remote = c.put("git_remote", "up", dict(url=str(mirror), repo="app", actions=["fetch"], project="flow"))
c.put("git_observation", digest(["flow", "app"]),
      dict(project="flow", repo="app", project_revision=p["rev"], remote="up", remote_revision=remote["rev"],
           ref="refs/heads/main", pin=head))

# An independent passing measurement of the current sources, as check.baseline stores one.
pins = delivery.heads(p)
plan = execution.attach(c, delivery_baseline.resolve(p, pins), p)
log = c.blob(b"unit passed\n")
report = dict(project="flow", revision=p["rev"], policy=digest(p["policy"]), pins=pins, verifier=c.instance,
              inputs=digest(plan["inputs"]), image=plan["image"], start=NOW, scope="local checks only",
              controls=plan["controls"], passed=True, finding_count=0, findings=[],
              tests=[dict(rule=spec["id"], state="passed", rc=0, missing=[], log_ref=log) for spec in plan["commands"]],
              observations=delivery_baseline.observations(c, p, pins))
for key in ("execution", "preserved_assets"):
    if key in plan:
        report[key] = plan[key]
c.put("check_baseline", "base-1", report)
c.put("check_baseline", "base-stale", dict(report, pins={"app": first}))

# A release request on the current pins, its active lease and the pinned candidate.
# The commits since the inventory head are released through the approved archive of `base-1`.
history = delivery_baseline.archive(c, p, "base-1")["history"]
t = delivery.request_release(c, dict(project="flow", expected=p["rev"], pins=pins, authorized=True,
                                     id="T-R", history=history))
local = c.need("worker", "local")
offline = c.need("profile", "offline")
slot = c.put("attempt", "att-r", dict(ticket=t["id"], worker="local", generation=local["generation"],
                                      state="active", started=NOW, role="implementation", project_revision=p["rev"],
                                      expires=LEASE, reserved_until=LEASE, profile_expires=None, fence="fence-r",
                                      intent=knowledge.pins(c, t), version=t.get("version", 0),
                                      route=dict(profile="offline", profile_revision=offline["rev"])))
c.put("reservation", "att-r", dict(status="reserved", ticket=t["id"]))
t = c.put("ticket", t["id"], dict(t, state="implementing", attempt="att-r", tries=1), t["rev"])
cand = delivery.pin_current(c, t, slot)
t = c.put("ticket", t["id"], dict(t, candidate=cand["id"]), t["rev"])

# A stored passing proof for exactly this preflight key: `check.run` answers from it.
_, _, spec, manifest, history, key = delivery.preflight(c, cand, review=True)
evidence = c.blob(b"verified\n")
c.put("proof", cand["id"], dict(state="passed", passed=True, verifier=c.instance, key=key, plan=spec,
                                candidate=cand["id"], project="flow", ticket=t["id"], ticket_version=t.get("version", 0),
                                start=NOW, run="run-r", cached=False, evidence=[evidence], manifest=manifest,
                                tests=[]))
c.put("verification", "run-r", dict(candidate=cand["id"], passed=True, run="run-r"))
print(cand["id"])
c.unlock()
c.close()
