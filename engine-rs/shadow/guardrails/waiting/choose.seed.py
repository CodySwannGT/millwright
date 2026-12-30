"""Waiting for `work.submit` in Rust. Synthetic projects, recorded answers and check baselines for engine-rs/shadow/guardrails.

No project has a current index: `delivery.heads` is not in Rust yet, so the requests in this
directory read guardrails with the index unknown or stale. Answers are written the way
`guardrail.assess` stores them. Clock: the comparison runs request N at 1767000000 + 10 * N.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402
import guardrail_answers  # noqa: E402

T0 = 1767000000
FAR = T0 + 300 * 86400
c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
policy = {"checks": [{"id": "unit", "cases": ["a", "b"]}, {"id": "lint"}],
          "remote_checks": [{"id": "remote-ci"}, "odd"],
          "quality": {"packs": ["python"]}}
c.put("project", "demo", dict(project="demo", policy=policy, gaps=[], repos={}, mirrors={}))
c.put("project", "bare", dict(project="bare", policy={}, gaps=[], repos={}, mirrors={}))
c.put("project", "stale", dict(project="stale", policy={}, gaps=[], repos={}, mirrors={}))
c.put("index", "stale", dict(sources={"app": "a" * 40}, readiness="b" * 64))
c.put("quality_intake", "stale", dict(pins={"app": "c" * 40}))
c.put("mission", "m-pay", dict(name="pay", project="demo", title="Take card payment online", active=True, needs=[]))
c.put("mission", "m-old", dict(name="old", project="demo", title="Login for staff", active=False, needs=[]))
c.put("incident", "i-1", dict(project="demo", restored=True))
c.put("incident", "i-2", dict(project="demo", restored=False))
c.put("ticket", "t-open", dict(project="demo", state="submitted", authorized=False))
c.put("ticket", "t-done", dict(project="demo", state="completed", authorized=True))
c.put("ticket", "t-wait", dict(project="demo", state="claimed", authorized=True))
c.put("check_baseline", "b-1", dict(project="demo", tests=[dict(
    rule="unit", expected=["a", "b"], case_results={"a": "passed", "b": "passed"}, passed_cases=["a", "b"],
    state="passed", controls=[dict(case="a", outcome="detected", hits=1), dict(case="b", outcome="survived")])]))


def answer(question, state, evidence=(), importance="medium", project="demo", **extra):
    area = question.partition(".")[0]
    data = dict(project=project, area=area, question=question, state=state, why="Seeded for the shadow run.",
                importance=importance, evidence=list(evidence), respondent_kind="agent", pins={}, risks=[],
                signals=[], **extra)
    c.put(guardrail_answers.KIND, guardrail_answers.key(project, question), data)


option = dict(id="add-tests", title="Add focused tests", tradeoffs="Slower builds.", spending="none")
paid = dict(id="buy", title="Buy a scanner", tradeoffs="Costs money.", spending="required")
answer("secrets.new", "covered", [dict(kind="check", id="unit", missed=False),
                                  dict(kind="statement", **{"from": "client"}, note="Vendor scans pushes.",
                                       at=T0 - 50, until=FAR)])
answer("behavior.pieces", "missing", importance="high", options=[option, paid])
answer("behavior.journeys", "missing", importance="low")
answer("code.types", "unknown", ask_client="Which type checker do you run?")
answer("code.bugs", "partial", [dict(kind="run", ref="ci/123", caught="planted", at=T0 - 50, until=T0 + 25)])
answer("code.unused", "covered", [dict(kind="run", ref="ci/9", caught="nothing", at=T0 - 900, until=T0 - 10)])
answer("shipping.undo", "missing", options=[option],
       choice=dict(option="add-tests", at=T0 - 5, respondent_kind="human", risks=[], ticket="t-open",
                   offer=option))
answer("shipping.gate", "partial", [dict(kind="check", id="lint", missed=False)],
       choice=dict(option="add-tests", at=T0 - 5, respondent_kind="human", risks=[], ticket="t-done",
                   offer=option))
answer("shipping.path", "missing", options=[option],
       choice=dict(option="add-tests", at=T0 - 5, respondent_kind="human", risks=[], ticket="t-wait",
                   offer=option))
answer("running.alarms", "missing", options=[option],
       choice=dict(option="none", at=T0 - 5, respondent_kind="human", risks=[]))
answer("access.accessible", "not_needed", [dict(kind="check", id="gone-check", missed=False)])
answer("review.peer", "partial", [dict(kind="check", id="remote-ci", missed=False)],
       ask="Does a second person read each change?", replaces="review.independent")
answer("security.vendor", "missing", ask="Does the vendor scan images?", options=[option])
answer("load.spikes", "covered", [], ask="Can it take a launch spike?")
answer("secrets.new", "missing", project="bare")
c.unlock()
c.close()
