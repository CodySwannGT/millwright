"""A project whose code host was read: one repository with a connection that may read it and
settings the factory kept, one without a connection, and one read too long ago. Answers cite the
settings as `guardrail.assess` keeps them; `quality.guardrails` reads them back against what was
kept. No request here reads the host itself (`host_settings.read` stays with Python), and
`guardrail.assess` needs a current index, which needs `delivery.heads`, not in Rust yet.
Clock: the comparison runs request N at 1767000000 + 10 * N."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402
import guardrail_answers  # noqa: E402
import host_settings  # noqa: E402
from core import digest  # noqa: E402

T0 = 1767000000
c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("project", "hosted", dict(project="hosted", branch="main", policy={}, gaps=[], repos={}, mirrors={"app": "/nonexistent/app", "lib": "/nonexistent/lib",
                                                                                           "old": "/nonexistent/old"}))
for repo, app in (("app", "gh-app"), ("old", "gh-old")):
    saved = c.put("github_app", app, dict(project="hosted", repo=repo, enabled=True,
                                          github=dict(permissions={"contents": "read", "issues": "write"})))
    settings = {"merge.checks": dict(readable=True, value=["ci / test", "lint"]),
                "merge.skip": dict(readable=True, value="administrators"),
                "merge.approvals": dict(readable=True, value=1),
                "secrets.scan": dict(readable=True, value=True),
                "secrets.push": dict(readable=False, why="The host does not show this connection")}
    read = T0 - 100 if repo == "app" else T0 - 30 * 86400
    c.put(host_settings.KIND, host_settings.key("hosted", repo),
          dict(project="hosted", repo=repo, tried=read, read=read, problem=None, connection=[app, saved["rev"]],
               settings=settings))
# A connection that may not read the code gives no settings.
c.put("github_app", "gh-lib", dict(project="hosted", repo="lib", enabled=True, github=dict(permissions={"issues": "write"})))


def host(repo, setting, value, at, **extra):
    return dict(dict(kind="host", repo=repo, setting=setting, id=setting, mark=digest(value), at=at, until=at + host_settings.GOOD,
                     caught="nothing"), **extra)


def answer(question, state, evidence, **extra):
    c.put(guardrail_answers.KIND, guardrail_answers.key("hosted", question),
          dict(dict(project="hosted", area=question.partition(".")[0], question=question, state=state,
                    why="Seeded for the shadow run.", importance="medium", evidence=evidence, respondent_kind="agent",
                    pins={}, risks=[], signals=[]), **extra))


NOW = T0 - 100
runs = dict(when=["push", "pull_request"], stops=True, skippable=False)
answer("secrets.new", "covered", [host("app", "secrets.scan", True, NOW, runs=runs), host("app", "secrets.push", True, NOW)])
answer("shipping.gate", "partial", [host("app", "merge.checks", ["ci / test", "lint"], NOW, runs=dict(when=["merge"])),
                                    host("old", "merge.checks", ["ci / test", "lint"], T0 - 30 * 86400),
                                    host("lib", "merge.checks", [], NOW)])
answer("review.independent", "partial", [host("app", "merge.approvals", 2, NOW),
                                         dict(kind="run", ref="ci/1", caught="nothing", at=T0 - 50, until=T0 + 900,
                                              runs=dict(when=["schedule"], every_days=7))])
answer("code.bugs", "covered", [host("nope", "merge.checks", [], NOW)])
c.unlock()
c.close()
