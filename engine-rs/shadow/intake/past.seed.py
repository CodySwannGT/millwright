"""Where the project's past is kept, on top of pages.seed.py.

The checkouts name where people find them, commits name tickets and pull requests in the common
ways, the project has lists of tickets, the graded round holds work that left no change, earlier
rounds read places and could not read others, and people answered about access and tools.
"""
import os
import runpy
import subprocess
from pathlib import Path

C = runpy.run_path(str(Path(__file__).parent / "pages.seed.py"), run_name="__main__")["C"]
from core import Context, digest  # noqa: E402
import intake  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
app, docs = home / "fixture" / "app", home / "fixture" / "docs"
GIT = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
ENV = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
           LC_ALL="C")
SEED_CLOCK = os.environ["MW_SHADOW_CLOCK"]
T0 = int(SEED_CLOCK)
tick = [1766800000]


def git(repo, *args):
    tick[0] += 1000
    os.environ["MW_SHADOW_CLOCK"] = str(tick[0])
    out = subprocess.run(GIT + ["-C", str(repo), *args], env=ENV, check=True, capture_output=True)
    os.environ["MW_SHADOW_CLOCK"] = SEED_CLOCK
    return out.stdout.decode().strip()


git(app, "remote", "add", "origin", "git@github.com:acme/app.git")
git(docs, "remote", "add", "origin", "https://GitHub.com/acme/Docs.git/")
for message in ("Fix checkout (#12)", "ENG-7: warm the cache\n\nCloses #12 and acme/lib#4.",
                "Merge pull request #15 from acme/night\n\nSee https://jira.example/browse/OPS-3",
                "Patch CVE-2024-1 and SHA-256 use", "Bump to v1.2#3.4 &#38; PR 9"):
    git(app, "commit", "-q", "--allow-empty", "-m", message)
c = Context(home, "seed")
p = c.get("project", "demo")
git(p["mirrors"]["app"], "fetch", "-q", str(app), "+main:main")

c.put("project", "demo", dict(p, tracker="gh-acme", trackers=["lin-acme", "none"]))
c.put("route", "gh-acme", dict(provider="github", target="acme/app", kind="issues"))
c.put("route", "lin-acme", dict(provider="linear", target={"team": "ENG"}))

record = intake._record(c, "demo")
did = dict(id="t-release", repo="app", done=C["readme"], base=C["readme"], did="Tagged v2 and ran the deploy.",
           ask="Cut the release the team cut.", change=digest(["tagged v2 and ran the deploy."]))
c.put("intake", "demo", dict(record, tasks=[*record["tasks"], did]), record["rev"])
r = c.get("intake_round", "r-c")
grade = dict(r["grade"], results=[*r["grade"]["results"], dict(task="t-release", result="partial", wrong=[])])
c.put("intake_round", "r-c", dict(r, tasks=[*r["tasks"], "t-release"], grade=grade,
                                  attempts=[*r["attempts"], dict(task="t-release", summary="Tagged.", guesses=[])]),
      r["rev"])
for rid, past in (("r-a", [dict(place="GitHub issues"), dict(place="Jira", why="No access.")]),
                  ("r-b", [dict(place="github ISSUES"), dict(place="Slack #ops", why="Not invited.")])):
    r = c.get("intake_round", rid)
    c.put("intake_round", rid, dict(r, past=past), r["rev"])

for key, kind, state, answered, extra in (
        ("vpn", "access", "answered", T0 - 1000, dict(answer="Yes, use the staging VPN.", by="Ana")),
        ("cli", "tool", "answered", T0 - 6000, dict(answer="Yes.", by="Bob")),
        ("token", "access", "open", None, {}),
        ("gh", "tool", "answered", T0 - 900, dict(answer="Nobody knows", by="Cy"))):
    c.put("intake_question", intake._key("demo", key), dict(
        project="demo", key=key, state=state, round="r-b", importance="medium", asked=T0 - 2000, kind=kind,
        ask=f"May sessions use {key}?", matters="Reading the past needs it.", version=1,
        **(dict(answered=answered, weight="medium") if answered else {}), **extra))
c.unlock()
c.close()
