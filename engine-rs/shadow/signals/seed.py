"""Synthetic projects, tickets, candidates, episodes, effects and grants for
engine-rs/shadow/signals/*.jsonl. No network: no route here can reach a provider in Rust or Python
without a credential file, and none exists.
Clock: the comparison runs request N at 1767000000 + 10 * N.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, digest  # noqa: E402
import signals  # noqa: E402

T0 = 1767000000
SHA1, SHA2, SHA4 = "1" * 40, "2" * 40, "4" * 40
c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
inst = c.need("system", "instance")["uuid"]


def project(ident, **k):
    c.put("project", ident, dict(dict(project=ident, policy={}, repos={}, mirrors={}), **k))


project("demo")
project("other")
project("hosted", tracker="gh-hosted")
project("tracked", tracker="elsewhere")


def ticket(ident, **k):
    c.put("ticket", ident, dict(dict(project="demo", state="ready", title=ident, priority=0,
                                     authorized=True, version=1), **k))


ticket("t1", candidate="cand1", attempt="att1")
ticket("t2")
ticket("t3", state="completed")
ticket("t4", candidate="cand2", attempt="att2")
ticket("t5", candidate="cand3", attempt="att3")
ticket("t6", candidate="cand4", attempt="att4")
ticket("t7", candidate="cand7", attempt="att7", blocked_by="ep-open")
c.put("candidate", "cand1", dict(project="demo", ticket="t1", attempt="att1", pins={"app": SHA1}))
c.put("candidate", "cand2", dict(project="demo", ticket="t4", attempt="att2", pins={"app": SHA2}))
c.put("candidate", "cand3", dict(project="demo", ticket="t5", attempt="att3", pins={"app": SHA2}))
c.put("candidate", "cand4", dict(project="demo", ticket="t6", attempt="att4", pins={"app": SHA4}))
c.put("candidate", "cand7", dict(project="demo", ticket="t7", attempt="att7", pins={"app": "7" * 40}))
c.put("candidate", "candx", dict(project="other", ticket="t1", attempt="att1", pins={}))
c.put("workspace", "att1", dict(candidate="cand1"))
c.put("workspace", "att2", dict(candidate="cand2"))
c.put("workspace", "att3", dict(candidate="cand3"))
c.put("workspace", "att4", dict(candidate="somewhere-else"))
c.put("workspace", "att7", dict(candidate="cand7"))
c.put("gate", "g-old", dict(at=T0 - 50, failed=True, candidate="cand7"))
c.put("episode", "ep-open", dict(count=1, at=T0 - 60, project="demo", recovered=False, candidates=["cand7"]))
c.put("release", "rel1", dict(project="demo", manifest=dict(ticket="t2", files=["a"])))
c.put("release", "relx", dict(project="other", manifest=dict(ticket="t9")))

# Incidents that already have tickets, so a failing signal joins them instead of opening one.
local = dict(id="local:demo")
for subject, ticket_id, env in (("api-down", "t2", "prod"), ("disk-full", "t3", None), ("queue", "t2", "stage")):
    obj = dict(project="demo", environment=env)
    key = signals.episode_key(local, {}, obj, subject, "assertion")
    c.put("episode", key, dict(count=2, at=T0 - 30, first=T0 - 90, project="demo", ticket=ticket_id,
                               recovered=False, recent=["older-signal"]))
grouped = signals.episode_key(local, {"group": "g1"}, dict(project="demo"), "x", "assertion")
c.put("episode", grouped, dict(count=1, at=T0 - 30, project="demo", ticket="t2", recovered=False))

# Questions and effects that chat.notify and integrations.send replay.
c.put("question", "q1", dict(project="demo", state="pending", audience=["alice", "bob"], tickets=["t1"],
                             question="Ship it?", rule="r1", fields=["answer"]))
c.put("question", "q2", dict(project="demo", state="answered", audience=["alice"], tickets=["t1"],
                             question="Done?", rule="r2", fields=[]))
c.put("question", "q3", dict(project="other", state="pending", audience=["alice"], tickets=[],
                             question="Elsewhere?", rule="r3", fields=[]))
c.put("question", "q4", dict(project="demo", state="pending", audience=["carol"], tickets=["t1"],
                             question="Who?", rule="r4", fields=[]))


def effect(route, action, key, body, **k):
    eid = digest([inst, route, action, key])
    c.put("effect", eid, dict(dict(route=route, revision=1, project="demo", state="delivered", action=action,
                                   fingerprint=digest(body), attempt=1, receipt="r1"), **k))
    return eid


effect("chat1", "notify", "q11", dict(text="Ship it? [q1 rev 1]", thread=None))
effect("gh1", "issue", "k1", dict(title="Bug"))
effect("gh1", "issue", "k2", dict(title="Later"), state="retry", after=T0 + 10 ** 6)
effect("gh1", "issue", "k3", dict(title="Unsure"), state="uncertain")
c.put("effect", "e-notify", dict(route="chat1", action="notify", state="uncertain", project="demo"))
c.put("effect", "e-issue", dict(route="obs1", action="issue", state="uncertain", project="demo"))
c.put("effect", "e-done", dict(route="gh1", action="issue", state="delivered", project="demo"))

# Sources an issue-scope change or a handoff reads.
for n, t in (("1", "t1"), ("2", "t2")):
    key = digest(["demo", "gh1/" + n])
    c.put("source", key, dict(route="gh1", revision="2026-01-0" + n, ticket=t, external="gh1/" + n,
                              body_hash=digest("")))

# Credentials the health report reads, a retired route and a bound GitHub App.
for ident, action, k in (("g-ok", "integration:dd1", {}), ("g-sign", "intake:dd1", {}),
                         ("g-old", "integration:dd2", dict(expires=T0 - 1)),
                         ("g-elsewhere", "integration:dd3", dict(project="other")),
                         ("g-off", "integration:dd4", dict(enabled=False))):
    c.put("grant", ident, dict(dict(enabled=True, expires=T0 + 10 ** 6, project="demo", action=action,
                                    actors=["owner"], file="nonexistent-key"), **k))
c.put("route", "retired", dict(project="demo", provider="slack", id="retired", enabled=False,
                               replaced_by="chat1", actions=["notify"], origin="", owned=True))
c.put("route", "foreign", dict(project="demo", provider="datadog", enabled=True, actions=["intake"],
                               origin="", owned=False, target=""))
c.put("route", "gh-app", dict(project="demo", provider="github", github_app="gh-app", enabled=True,
                              actions=["pr", "sync"], origin="https://api.github.com",
                              target="octo/widgets", owned=True, auth="github-app"))
c.put("github_app", "gh-bound", dict(project="demo", enabled=True))
c.put("git_effect", "pub2", dict(remote="gh-app", state="pending", ref="refs/heads/b"))
c.put("signal", "seen-signal", dict(route="obs-seen", project="demo", state="ok"))
c.put("sync", "dd-bad", dict(complete=False, reason="http_500"))
c.unlock()
c.close()
