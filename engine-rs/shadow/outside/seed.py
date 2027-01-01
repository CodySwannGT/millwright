"""Places outside the factory for engine-rs/shadow/outside: projects with and without issue lists,
tickets in every state a place sees, and keys that read, open tickets, ended or were switched off.

The keys are short made-up names, never the shape of a real one: a request names its place with
`"token": "outside:NAME-key"`.
"""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, digest, now  # noqa: E402
import knowledge  # noqa: E402
import work  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
c = Context(home, "seed")
T = now()
# One project the factory knows from its source, so that a place can ask about it.
app = home / "fixture" / "app"
app.mkdir(parents=True)
(app / "README.md").write_text("# App\n\nDeploys run from main on Fridays.\nRefunds are made by hand.\n")
ENV = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
           LC_ALL="C")
for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "Start"]):
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-C", str(app),
                    *args], env=ENV, check=True, capture_output=True)
knowledge.handle(c, "project.adopt", dict(id="demo", repos={"app": str(app)}, policy=dict(static_only=True)))
knowledge.handle(c, "ontology.put", dict(project="demo", id="deploy-day", meaning="Deploys run on Fridays",
                                         scope="demo", source="owner"))
for pid, extra in (("listed", dict(tracker="gh-1", trackers=["lin-1"])), ("wide", dict(tracker="gh-1")),
                   ("other", {})):
    c.put("project", pid, dict(branch="main", repos={}, mirrors={"app": "/nonexistent/app.git", "web": "/x"},
                               dependencies={}, gaps=[], policy=dict(intent={}), **extra))
c.put("route", "gh-1", dict(provider="github", target="acme/app", repo="app", project="listed"))
c.put("route", "lin-1", dict(provider="linear", target="ENG", project="listed"))


def ticket(key, project="demo", **extra):
    t = work.submit(c, dict(id=key, project=project, title=extra.pop("title", "Change " + key),
                            scope=["docs/" + key], acceptance=["works"], dedup="d-" + key, value="Why " + key,
                            risk="routine", recovery="revert", budget=dict(cash=0, seconds=600)))
    return c.put("ticket", key, dict(t, **extra))


ticket("T-READY")
ticket("T-HOLD", hold=True)
ticket("T-GAPS", scope=[], acceptance=[])
ticket("T-OK", authorized=True)
ticket("T-RUN", state="implementing")
ticket("T-CHECK", state="observing")
ticket("T-STOP", state="suspended")
ticket("T-DONE", state="completed", title="Add dark mode")
ticket("T-GONE", state="cancelled")
ticket("T-SHUT", state="ready", external_closed=True)
ticket("T-SECRET", title="Rotate the password: hunter2xyz today")
ticket("T-TOOL", instrument=True)
ticket("T-LEAD", role="foreman")
ticket("T-MINE", opened_by=dict(place="desk"), title="Opened by the desk")
ticket("T-OUT", opened_by=dict(place="desk", link="https://chat.example/t/9"), state="completed",
       title="Add dark mode")
ticket("T-OTHER", project="other")
for n, project in ((1, "listed"), (2, "listed")):
    t = ticket(f"T-ISSUE-{n}", project=project, external=f"gh-1/{40 + n}")
    c.put("source", digest([project, t["external"]]), dict(route="gh-1" if n == 1 else "lin-1"))
for n in range(50):
    ticket(f"T-BUSY-{n}", project="other", opened_by=dict(place="busy"))


def key(name, **g):
    c.put("access", digest("outside:" + name + "-key"), dict(dict(outside=name, projects=["demo"], may="read",
                                                                  enabled=True, made=T - 500), **g))


key("desk", projects=["demo", "listed", "wide"], may="tickets")
key("reader", source=True, expires=T + 86400)
key("busy", may="tickets")
key("old", expires=T - 1)
key("off", enabled=False)
key("lost", projects=["gone"])
for pid, tickets in (("listed", "chosen"), ("wide", "everything")):
    c.put("ticket_start", pid, dict(project=pid, tickets=tickets, ready=[], hold=[], authors=[], limits={},
                                    routes={"gh-1": T - 10, "lin-1": T - 10}))
c.put("outside_used", "desk", dict(at=T - 100))
c.put("outside_used", "reader", dict(at=T - 7200))
c.unlock()
c.close()
