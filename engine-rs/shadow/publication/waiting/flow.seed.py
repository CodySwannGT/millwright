"""Waiting for `work.current` in Rust (`work.rs` still hands `ticket_refinement.plan` to Python, so
`git.publish` goes to Python at its preflight) and for `ontology.index` to agree with Python on the
readiness digest (the knowledge suite's `fresh` and `rebuild` differ the same way). A verified
candidate and a local bare remote for engine-rs/shadow/publication/waiting/flow.jsonl: `git.fetch`
of an unchanged remote and `git.publish` of the candidate succeed without network.

The mirror, the remote and the candidate's checkout live beside the twins and are prepared here
through Python's own `git.prepare` and `git.commit`. The twins share them: `git.fetch` finds the
remote equal to the mirror, so it moves nothing, and the first twin to publish pushes the branch
that the second then finds in place and confirms. Each lease runs far beyond any wall-clock time a
run can see (`work.current` reads `time.time()`); the passing proof is stored for exactly the
candidate's preflight key.
"""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402
import delivery  # noqa: E402
import knowledge  # noqa: E402
import publication  # noqa: E402
import work  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
c = Context(home, "seed")
NOW = 1767000000
LEASE = 4102444800  # 2100-01-01
outside = home.parent / "publication-flow"
mirror, remote = outside / "app", outside / "remote.git"
mirror.mkdir(parents=True, exist_ok=True)
env = dict(PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
           GIT_AUTHOR_DATE="@1767000000 +0000", GIT_COMMITTER_DATE="@1767000000 +0000",
           GIT_AUTHOR_NAME="Seed", GIT_AUTHOR_EMAIL="seed@localhost",
           GIT_COMMITTER_NAME="Seed", GIT_COMMITTER_EMAIL="seed@localhost")


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()


git(mirror, "init", "-q", "-b", "main")
(mirror / "app.js").write_text("export const answer = 42;\n")
git(mirror, "add", "-A")
git(mirror, "commit", "-q", "-m", "start")
head = git(mirror, "rev-parse", "HEAD")
git(outside, "clone", "-q", "--bare", str(mirror), str(remote))

c.put("project", "pub", dict(branch="main", repos={}, mirrors={"app": str(mirror)}, dependencies={}, gaps=[],
                             inventory={"app": {"head": head}}, managed=False, policy={}))
p = c.need("project", "pub")
t = work.submit(c, dict(id="T-P", project="pub", title="Answer more", scope=["app/**"], acceptance=["works"],
                        verification={"works": {"path": "app/app.js", "contains": "43"}}, dedup="d-T-P"))
local = c.need("worker", "local")
offline = c.need("profile", "offline")
slot = c.put("attempt", "att-p", dict(ticket=t["id"], worker="local", generation=local["generation"],
                                      state="active", started=NOW, role="implementation", project_revision=p["rev"],
                                      expires=LEASE, reserved_until=LEASE, profile_expires=None, fence="fence-p",
                                      intent=knowledge.pins(c, t), version=t.get("version", 0),
                                      route=dict(profile="offline", profile_revision=offline["rev"])))
c.put("reservation", "att-p", dict(status="reserved", ticket=t["id"], limits={"storage": 10**9}))
t = c.put("ticket", t["id"], dict(t, state="implementing", attempt="att-p", tries=1, authorized=True), t["rev"])

# The candidate, through Python's own checkout and commit.
w = delivery.prepare(c, dict(ticket="T-P", attempt="att-p"))
checkout = Path(w["paths"]["app"])
(checkout / "app.js").write_text("export const answer = 43;\n")
git(checkout, "add", "-A")
git(checkout, "commit", "-q", "-m", "T-P answer more")
cand = delivery.commit(c, dict(ticket="T-P", attempt="att-p"))
t = c.need("ticket", "T-P")
if t.get("candidate") != cand["id"]:
    t = c.put("ticket", "T-P", dict(t, candidate=cand["id"]), t["rev"])

_, _, spec, manifest, history, key = delivery.preflight(c, cand, review=True)
evidence = c.blob(b"verified\n")
c.put("proof", cand["id"], dict(state="passed", passed=True, verifier=c.instance, key=key, plan=spec,
                                candidate=cand["id"], project="pub", ticket="T-P", ticket_version=t.get("version", 0),
                                start=NOW, run="run-p", cached=False, evidence=[evidence], manifest=manifest,
                                tests=[]))
c.put("verification", "run-p", dict(candidate=cand["id"], passed=True, run="run-p"))

publication.handle(c, "git.connect", dict(id="rem", project="pub", repo="app", url=str(remote),
                                          actions=["fetch", "publish"], zero_charge=True))
publication.handle(c, "git.connect", dict(id="fetch-only", project="pub", repo="app", url=str(remote),
                                          actions=["fetch"]))
print(cand["id"], c.need("git_remote", "rem")["rev"])
c.unlock()
c.close()
