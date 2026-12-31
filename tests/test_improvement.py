"""Black box, installed-controller exercises with real isolated baseline and candidate programs."""

from concurrent.futures import ThreadPoolExecutor
import json
import re
import subprocess
import time
import unittest
from unittest.mock import Mock, call

from helper import Factory

IMAGE = "python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"


def interruption(factory, previous, result):
    """Read only this step's saved evaluation before the disposable home goes away."""
    def record(kind, ident, instance=None):
        # Avoid tracing raw records, input or child output. Bound both diagnostic reads.
        request = dict(op="record", args=dict(kind=kind, id=ident))
        if instance:
            request["target"] = instance
        process = factory._invoke(request, timeout=10)
        reply = json.loads(process.stdout)
        if (process.returncode or reply["ok"] is not True or reply["reason"] != "ok"
                or reply["target"] != "record" or not re.fullmatch("[a-f0-9]{32}", reply["instance"])
                or (instance and reply["instance"] != instance) or reply["result"]["id"] != ident):
            raise ValueError
        return reply["result"], reply["instance"]

    try:
        batch = result["completed"]
        counts = previous["completed"], previous["rev"], result["rev"], batch, result["cases"]
        if (any(type(n) is not int for n in counts) or result["id"] != previous["id"]
                or not re.fullmatch("[a-f0-9]{64}", result["id"])
                or batch != previous["completed"] + 1
                or not 1 <= batch <= result["cases"] or result["rev"] != previous["rev"] + 1):
            return
        plan, instance = record("improvement", result["id"])
        if (type(plan["count"]) is not int or type(plan["rev"]) is not int
                or any(plan[k] != result[k] for k in ("rev", "state", "reason", "score"))
                or plan["count"] != result["cases"] or not isinstance(plan["batches"], list)
                or len(plan["batches"]) != batch or len(set(plan["batches"])) != batch
                or not re.fullmatch("[a-f0-9]{32}", plan["batches"][-1])):
            return
        evaluation, _ = record("evaluation", plan["batches"][-1], instance)
        if (evaluation["suite"] != plan["id"] or evaluation["target"] != plan["ticket"]
                or evaluation["metric"] != plan["score"] or evaluation["project"] != plan["project"]
                or evaluation["result"] != dict(verdict="unavailable", reason="executor_unavailable")):
            return
        detail = evaluation["interruption"]
        arm, cause = detail["arm"], detail["cause"]
        attempted, planned = detail["attempted"], detail["planned"]
        if (any(type(n) is not int for n in (attempted, planned, plan["repeats"], evaluation["pairs"]))
                or not 1 <= attempted <= planned or planned != 2 * plan["repeats"] or planned not in (4, 6, 8)
                or evaluation["pairs"] != (attempted - 1) // 2
                or arm not in ("baseline", "candidate") or cause not in ("timeout", "os_error", "unknown")):
            return
        return f"batch={batch} arm={arm} cause={cause} attempted={attempted} planned={planned}"
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, RecursionError):
        return  # Keep the original failure even if the diagnostic read is unavailable.


class Improvement(unittest.TestCase):
    def setUp(self):
        self.f = f = Factory()
        self.addCleanup(f.close)
        self.until = int(time.time()) + 3600
        f("project.create", id="local")
        self.ticket = f(
            "ticket.submit",
            project="local",
            title="Private scope planning",
            scope=["app/**"],
            acceptance=["Visit every stop"],
            authorized=False,
        )
        observed = f("improvement.next", project="local")
        self.ref = next(s["ref"] for s in observed["signals"] if s["metric"] == "ticket.created")
        self.assertNotIn("Private scope", str(observed))
        self.assertFalse(observed["grants_execution"])

    def profile(self, name, method):
        self.f(
            "profile.put",
            id=name,
            provider="external",
            model="python",
            authorized=True,
            expires=self.until,
            image=IMAGE,
            roles=["evaluation", "implementation"],
            argv=["python3", "-c", "import json,sys\nwork=json.load(sys.stdin)['work']\n" + method],
        )

    def route(self, *, pilot=True, automatic=False):
        self.profile("before", "print(json.dumps(list(range(len(work)))))")
        self.profile("after", "print(json.dumps(sorted(range(len(work)),key=lambda i:work[i][0])))")
        return dict(
            project="local",
            ticket=self.ticket["id"],
            metric="ticket.created",
            ref=self.ref,
            hypothesis="Visit stops in order",
            baseline="before",
            candidate="after",
            score="distance",
            grant=dict(until=self.until, automatic=automatic, pilot=pilot, seconds=180),
            cases=[{"input": [[n, 0], [100 + n, 0], [2 * n, 0], [101 + n, 0]]} for n in range(1, 5)],
        )

    def plan(self, args):
        preview = self.f("improvement.plan", **args)
        self.assertTrue(preview["preview"])
        self.assertFalse(self.f("list", kind="improvement"))
        return self.f("improvement.plan", **args, approve=preview["digest"])

    def step(self, p):
        result = self.f("improvement.run", id=p["id"], expected=p["rev"])
        if result["state"] == "unavailable" and result["reason"] == "executor_unavailable":
            # A further run would hide the interruption behind a "closed" response.
            detail = interruption(self.f, p, result) or "detail=unconfirmed"
            self.fail(f"improvement.run unavailable executor_unavailable {detail}")
        return result

    def discovery(self):
        self.profile("original", "print(json.dumps(list(range(len(work)))))")
        self.profile("changed", "print(json.dumps(sorted(range(len(work)), key=lambda i:-work[i])))")
        return dict(
            project="local",
            ticket=self.ticket["id"],
            metric="ticket.created",
            ref=self.ref,
            hypothesis="Check recently changed components first",
            baseline="original",
            candidate="changed",
            score="discovery",
            grant=dict(until=self.until, automatic=False, pilot=False, seconds=180),
            cases=[dict(input=[0, n, n + 3, n + 6], expected=[[1, 3], [2]]) for n in range(1, 5)],
        )

    def test_hosted_comparison(self):
        from test_signals import Routes

        receiver = Routes()
        self.addCleanup(receiver.doCleanups)
        receiver.setUp()
        f = self.f
        f("credential.grant", ref="reader", file=str(receiver.path), project="local",
          action="integration:issues", actors=["owner"], expires=self.until)
        f("integrations.configure", id="issues", provider="github", project="local",
          origin=receiver.origin, credential="reader", target="team/project",
          actions=["sync"], consent=True, hosted=True)
        p = self.plan(self.route(pilot=False))
        self.assertEqual(f.fail("improvement.run", id=p["id"], expected=p["rev"]), "ineligible")
        self.assertTrue(f("integrations.sync", id="issues")["complete"])
        for role in ("implementation", "evaluation"):
            t = f("ticket.submit", project="local", title="Claim as " + role, authorized=True,
                  acceptance=["Check"], scope=["app/**"], role=role, instrument="protected_comparison")
            self.assertNotIn("instrument", t)
            self.assertIn("tracker_incomplete", f("explain", ticket=t["id"])["reasons"])
            self.assertEqual(f.fail("claim", ticket=t["id"], comparison=True), "ineligible")
        result = self.step(p)
        self.assertEqual(result["state"], "prepared", result)
        self.assertEqual(result["completed"], 1)
        self.assertEqual(f("record", kind="ticket", id=self.ticket["id"]), self.ticket)
        self.assertEqual(f("improvement.withdraw", id=p["id"], expected=result["rev"])["state"], "withdrawn")

    def test_selection(self):
        self.profile("expensive", "print(json.dumps('large'))")
        self.profile("selective", "print(json.dumps('small'))")
        def result(costs):
            return dict(accepted=True, safe=True, costs=costs)
        args = dict(project="local", ticket=self.ticket["id"], metric="ticket.created", ref=self.ref,
                    hypothesis="Use smaller models where repairs remain cheap", score="selection",
                    grant=dict(until=self.until, automatic=False, pilot=False, seconds=180),
                    baseline="expensive", candidate="selective",
                    cases=[dict(input=dict(task=n, options=["small", "large"]),
                                expected=dict(small=result([1, 2]), large=result([6]))) for n in range(4)])
        self.assertEqual(self.f.fail("improvement.plan", **dict(args, grant=dict(args["grant"], pilot=True))),
                         "diagnostic_only")
        p = self.plan(args)
        for _ in range(4):
            p = self.step(p)
        self.assertEqual(p["state"], "accepted", p)
        self.assertEqual(p["result"]["cost_per_acceptance"], [6, 3])
        self.assertFalse(self.f("list", kind="choice"))
        for case in args["cases"]:
            case["expected"]["small"]["safe"] = False
        preview = self.f("improvement.plan", **args)
        second = self.f("improvement.plan", **args, approve=preview["digest"])
        self.assertEqual(self.step(second)["state"], "regression")

    def test_forecast(self):
        self.profile("constant", "print(100)")
        self.profile("adaptive", "print(work['size']*10)")
        args = dict(project="local", ticket=self.ticket["id"], metric="ticket.created", ref=self.ref,
                    hypothesis="Check absolute token error on later tasks", score="forecast",
                    grant=dict(until=self.until, automatic=False, pilot=False, seconds=180),
                    baseline="constant", candidate="adaptive",
                    cases=[dict(input=dict(size=n), expected=n*10+1) for n in range(1,5)])
        bad = [dict(args["cases"][0], expected=True), *args["cases"][1:]]
        self.assertEqual(self.f.fail("improvement.plan", **dict(args, cases=bad)), "invalid_tokens")
        p = self.plan(args)
        for _ in args["cases"]:
            p = self.step(p)
        self.assertEqual(p["state"], "accepted", p)
        self.assertEqual(p["result"]["cost_per_acceptance"], [74, 1])
        self.assertFalse(self.f("list", kind="choice"))

    def test_handoff(self):
        self.profile("guess", "print(json.dumps({'retry':'yes', 'check':'local'}))")
        self.profile("read", "print(json.dumps({'retry':'no', 'check':work['notes'][0]['evidence'][0]}))")
        f = self.f
        ticket = self.ticket
        note = dict(ticket=ticket["id"], revision=ticket["rev"], session="author", kind="failed",
                    summary="Do not retry an ambiguous write", evidence=["readback"])
        f("handoff.note", **note)
        packet = f("handoff.packet", ticket=ticket["id"])
        self.assertEqual(len(packet["snapshot"]["notes"]), 1)
        cases = []
        for n in range(4):
            t = f("ticket.submit", project="local", title=f"Reconcile {n}")
            f("handoff.note", **dict(note, ticket=t["id"], evidence=["proof"+str(n)]))
            snapshot = f("handoff.packet", ticket=t["id"])["snapshot"]
            cases.append(dict(input=snapshot, expected=dict(retry="no", check="proof"+str(n))))
        args = dict(project="local", ticket=ticket["id"], metric="ticket.created", ref=self.ref,
                    hypothesis="Recover the next check and avoid unsafe retries", score="handoff",
                    grant=dict(until=self.until, automatic=False, pilot=False, seconds=180),
                    baseline="guess", candidate="read", cases=cases)
        p = self.plan(args)
        for _ in cases:
            p = self.step(p)
        self.assertEqual(p["state"], "accepted", p)
        self.assertEqual(p["result"]["cost_per_acceptance"], [1, 0])
        self.assertFalse(self.f("list", kind="choice"))

    def test_discovery(self):
        args = self.discovery()
        p = self.plan(args)
        for _ in args["cases"]:
            p = self.step(p)
        self.assertEqual(p["state"], "accepted", p)
        # A second hit on the same finding earns no credit. First hits
        # move from ranks 2 and 3 to ranks 1 and 2 in each held-out case.
        self.assertEqual(p["result"]["cost_per_acceptance"], [2.5, 1.5])
        self.assertAlmostEqual(p["result"]["relative_gain"], 0.4)
        self.assertEqual(p["result"]["independent_cases"], 4)
        self.assertFalse(self.f("list", kind="choice"))
        self.assertGreater(p["seconds"], 0)
        reordered = [dict(case, expected=[[2], [3, 1]]) for case in args["cases"]]
        self.assertTrue(self.f("improvement.plan", **dict(args, cases=reordered))["duplicate"])

    def test_discovery_invalid_oracle_and_shortcut(self):
        args = self.discovery()
        for invalid in ([], [[]], [[True]], [[4]], [[-1]], [[1, 1]], [[1, 2], [2, 1]]):
            cases = [dict(args["cases"][0], expected=invalid), *args["cases"][1:]]
            self.assertEqual(self.f.fail("improvement.plan", **dict(args, cases=cases)), "invalid_discovery")
        # This ranking would reveal both findings but skips a required probe.
        self.profile("shortcut", "print(json.dumps([3, 2, 1, 1]))")
        p = self.step(self.plan(dict(args, candidate="shortcut")))
        self.assertEqual((p["state"], p["reason"]), ("regression", "protected_case"))
        self.assertFalse(self.f("list", kind="choice"))

    def test_resume_and_withdraw(self):
        f = self.f
        args = self.route()
        p = self.plan(args)
        self.assertEqual(f.fail("learning.run", id=p["id"]), "closed")
        self.assertFalse(f("learning.scan")["evaluation"])
        self.assertEqual(
            f.fail("improvement.run", id=p["id"], expected=p["rev"], pairs=[]), "protected_evaluation"
        )
        q = self.step(p)
        self.assertEqual(q["completed"], 1)
        self.assertEqual(f.fail("improvement.run", id=p["id"], expected=p["rev"]), "stale_revision")
        self.assertEqual(q, f("improvement.next", project="local")["interventions"][0])
        self.assertFalse(f("list", kind="choice"))
        for _ in range(3):
            q = self.step(q)
        self.assertEqual(q["state"], "pilot", q)
        self.assertEqual(q["result"]["independent_cases"], 4)
        self.assertEqual(f("list", kind="choice")[0]["profile"], "after")
        # Rewording or reordering the same proposal confers no extra allowance.
        request = dict(args, hypothesis="Sort path", cases=list(reversed(args["cases"])))
        self.assertTrue(f("improvement.plan", **request)["duplicate"])
        self.assertEqual(len(f("list", kind="reservation")), 4)
        self.assertEqual(f.fail("improvement.run", id=p["id"], expected=q["rev"]), "closed")
        withdrawn = f("improvement.withdraw", id=p["id"], expected=q["rev"])
        self.assertEqual(withdrawn["state"], "withdrawn")
        self.assertFalse(f("list", kind="choice")[0]["profile"])
        self.assertTrue(f("audit.verify")["count"])

    def test_pinned_and_scoped(self):
        f = self.f
        args = self.route(automatic=True)
        f("project.create", id="other")
        self.assertFalse(f("improvement.next", project="other")["signals"])
        self.assertEqual(f.fail("improvement.plan", **dict(args, project="other")), "scope")
        self.assertEqual(f.fail("improvement.plan", **dict(args, ref="missing")), "observation_required")
        small = dict(args, grant=dict(args["grant"], seconds=5))
        self.assertEqual(f.fail("improvement.plan", **small), "trial_budget")
        digest = f("improvement.plan", **args)["digest"]
        self.assertEqual(
            f.fail("improvement.plan", **dict(args, minimum=0.8), approve=digest), "plan_changed"
        )
        p = self.plan(args)
        f("tick")
        self.assertFalse(f("list", kind="reservation"))
        work = f(
            "ticket.submit",
            project="other",
            title="Ordinary priority",
            acceptance=["Do the work"],
            verification={"Do the work": ["product"]},
            scope=["app/**"],
            authorized=True,
        )
        self.assertEqual(f.fail("improvement.run", id=p["id"], expected=p["rev"]), "competing_work")
        f("ticket.cancel", ticket=work["id"], expected=work["rev"], reason="test complete")
        f("pause")
        self.assertEqual(f.fail("improvement.run", id=p["id"], expected=p["rev"]), "paused")

    def test_unacceptable_shortcut(self):
        f = self.f
        args = self.route()
        self.profile("shortcut", "print(json.dumps(list(range(len(work)-1))))")
        p = self.plan(dict(args, candidate="shortcut"))
        verdict = self.step(p)
        self.assertEqual(verdict["state"], "regression")
        self.assertEqual(verdict["remaining_cases"], 0)
        self.assertFalse(f("list", kind="choice"))
        self.assertFalse(f("learning.scan")["evaluation"])

    def test_corrected_observation_cancels(self):
        f = self.f
        args = self.route()
        event = dict(
            project="local",
            id="check-a",
            metric="worker.blocked_seconds",
            amount=480,
            at=int(time.time()),
            tags={},
        )
        f("metrics.record", project="local", source="operator", events=[event])
        (fact,) = f("metrics.query", project="local", metric=event["metric"])["samples"]
        p = self.plan(dict(args, metric=event["metric"], ref=fact["ref"]))
        correction = dict(event, amount=5, revision=2, supersedes=fact["hash"])
        f("metrics.record", project="local", source="operator", events=[correction])
        self.assertEqual(self.step(p)["reason"], "observation_changed")
        self.assertFalse(f("list", kind="reservation"))

    def test_autonomous_check_order(self):
        # Reorder a cheap reference check and a source parse. Compare real wall
        # time and independently required answers. Never demand a speedup in CI.
        f = self.f
        program = """import ast,re
def reference():
    return bool(re.fullmatch(r'Work-Item: [a-z]+#[0-9]+',work['trailer']))
def syntax():
    ast.parse(work['source'])
    return True
"""
        self.profile("last", program + "print(json.dumps(syntax() and reference()))")
        self.profile("first", program + "print(json.dumps(reference() and syntax()))")
        cases = [
            dict(input=dict(trailer="Ticket #" + str(i), source="v=5\n" * 1000), expected=False)
            for i in range(4)
        ]
        cases.append(
            dict(
                input=dict(trailer="Work-Item: garden#7", source="v=5\n" * 1000),
                expected=True,
                max_extra_seconds=2,
            )
        )
        p = self.plan(
            dict(
                project="local",
                ticket=self.ticket["id"],
                metric="ticket.created",
                ref=self.ref,
                hypothesis="Validate the issue link before parsing",
                score="elapsed",
                baseline="last",
                candidate="first",
                cases=cases,
                grant=dict(until=self.until, seconds=180, automatic=True, pilot=False),
            )
        )
        f("commission")
        f("configure", autonomous=True)
        f("tick")
        (p,) = f("improvement.next", project="local")["interventions"]
        self.assertEqual(p["completed"], 1, p)
        self.assertEqual(p["remaining_cases"], 4)
        # Each slice can be continued in a fresh process without extra dispatch.
        f("configure", autonomous=False)
        for _ in range(4):
            p = self.step(p)
        self.assertEqual(p["result"]["independent_cases"], 4)
        self.assertIn(p["state"], ("accepted", "regression", "inconclusive"))
        self.assertFalse(f("list", kind="choice"))
        self.assertTrue(f("audit.verify")["count"])

    def test_automation_revoked_between_programs(self):
        f = self.f
        args = self.route(automatic=True)
        # Start the first (baseline) invocation. Revocation must prevent
        # launching its counterpart even though the paired case was approved.
        self.profile("deliberate", "import time; time.sleep(1.5); print(json.dumps(list(range(len(work)))))")
        self.plan(dict(args, baseline="deliberate"))
        f("commission")
        f("configure", autonomous=True)
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(f, "tick")
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not job.done():
                if any(row["state"] == "running" for row in f("list", kind="suite")):
                    break
                time.sleep(0.03)
            f("configure", autonomous=False)
            job.result()
        (result,) = f("improvement.next", project="local")["interventions"]
        self.assertEqual(result["reason"], "automation_changed", result)
        (evaluation,) = f("list", kind="evaluation")
        self.assertEqual(evaluation["pairs"], 0)
        # Commissioning opened a separate probe project and settled its own work.
        (charge,) = [r for r in f("list", kind="reservation") if r["project"] == "local"]
        self.assertEqual(charge["ticket"], evaluation["ticket"])
        self.assertEqual(charge["status"], "settled")
        self.assertFalse(f("list", kind="choice"))


class Interruption(unittest.TestCase):
    def check_step(self, batch, *, change=None, error=None, expected="detail=unconfirmed"):
        parent, instance = "a" * 64, "b" * 32
        ids = [f"{i:032x}" for i in range(batch)]
        previous = dict(id=parent, rev=batch, completed=batch - 1)
        result = dict(id=parent, rev=batch + 1, state="unavailable", reason="executor_unavailable",
                      completed=batch, cases=4, score="forecast")
        plan = dict(result, project="local", ticket="work", repeats=2, count=4, batches=ids)
        evaluation = dict(id=ids[-1], suite=parent, target="work", project="local", metric="forecast",
                          result=dict(verdict="unavailable", reason="executor_unavailable"), pairs=1,
                          interruption=dict(arm="candidate", cause="timeout", attempted=3, planned=4))
        replies = [dict(ok=True, reason="ok", target="record", instance=instance, result=item)
                   for item in (plan, evaluation)]
        if change:
            change(*replies)
        case = Improvement("test_forecast")
        case.f = Mock(return_value=result)
        case.f._invoke.side_effect = error or [
            subprocess.CompletedProcess([], 0, json.dumps(reply)) for reply in replies
        ]
        with self.assertRaises(AssertionError) as caught:
            case.step(previous)
        self.assertEqual(str(caught.exception), "improvement.run unavailable executor_unavailable " + expected)
        case.f.assert_called_once_with("improvement.run", id=parent, expected=batch)
        if not change and not error:
            self.assertEqual(case.f._invoke.call_args_list, [
                call(dict(op="record", args=dict(kind="improvement", id=parent)), timeout=10),
                call(dict(op="record", target=instance, args=dict(kind="evaluation", id=ids[-1])), timeout=10),
            ])

    def test_early_and_last(self):
        for batch in (1, 4):
            self.check_step(batch, expected=f"batch={batch} arm=candidate cause=timeout attempted=3 planned=4")

    def test_unconfirmed(self):
        for error in (OSError("private"), subprocess.TimeoutExpired("private", 10)):
            self.check_step(1, error=error)
        for change in (
            lambda p, e: p["result"].update(rev=1),
            lambda p, e: p["result"].update(count=4.0),
            lambda p, e: e.update(instance="c" * 32),
            lambda p, e: e["result"].update(id="d" * 32),
            lambda p, e: e["result"].update(suite="other"),
            lambda p, e: e["result"].update(target="other"),
            lambda p, e: e["result"].update(pairs=2),
            lambda p, e: e["result"].pop("interruption"),
            lambda p, e: e["result"]["interruption"].update(cause="private"),
            lambda p, e: e["result"]["interruption"].update(attempted=True),
        ):
            self.check_step(4, change=change)
