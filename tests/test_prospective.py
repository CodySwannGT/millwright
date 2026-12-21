"""External agent work with separate sessions and independently signed release readback."""
import hashlib
import json
import os
import subprocess
import time
import unittest

from helper import BIN
import test_feedback
import test_signals
import test_standing_outcomes


class Effort(unittest.TestCase):
    def setUp(self):
        observer = self.observer = test_feedback.ReleaseEvidence()
        self.addCleanup(observer.doCleanups)
        observer.setUp()
        f = self.f = observer.f
        self.ticket = f("ticket.submit", project="garden", title="Improve handoff")["id"]
        self.start = dict(ticket=self.ticket, revision=1, group="docs", mark=self.mark(0),
                          tokens=dict(input=5, output=6), probability=.75)
        self.seal = dict(ticket=self.ticket, expected=2, mark=self.mark(4), action="seal",
                         tree="5"*40, build="SELF-"+"5"*12)

    def mark(self, n):
        return dict(stream="a"*64, model="small", counts=dict(input=n, output=n))

    def report(self):
        return self.f("effort.report", project="garden", ticket=self.ticket)

    def deliver(self, **change):
        o = self.observer
        stamp = int(time.time())
        work = hashlib.sha256(json.dumps(["garden", self.seal["build"]], separators=(",", ":")).encode()).hexdigest()
        row = dict(o.row, at=stamp, work=work, **change)
        o.send(row, at=stamp)
        return row

    def test_prediction(self):
        f = self.f
        need = dict(project="garden", id="prospective")
        f("mission.set", **need, title="Delivery", needs=[dict(kind="effort", id="scored", sample=1)])
        gap, = [x for x in f("mission.scan", project="garden")["agent"] if x["kind"] == "effort"]
        self.assertFalse(f("record", kind="ticket", id=gap["ticket"])["authorized"])
        f("effort.start", **self.start)
        other = f("ticket.submit", project="garden", title="Separate")["id"]
        f.fail("effort.start", **dict(self.start, ticket=other))
        args = dict(ticket=other, stream="a"*64, model="small", stage="implement",
                    start=self.mark(0)["counts"], end=self.mark(1)["counts"])
        self.assertEqual(f.fail("feedback.usage", **args), "meter_managed")
        f("effort.advance", ticket=self.ticket, expected=1, action="checkpoint", mark=self.mark(1))
        self.assertEqual(f.fail("effort.advance", **dict(self.seal, expected=1)), "stale_revision")
        f("effort.advance", **self.seal)
        self.assertIsNone(self.report()["without_recovery"])
        self.assertEqual(self.report()["error"], dict(input=-1, output=-2))
        self.assertIsNone(self.report()["api_equivalent"])
        row = self.deliver(recovery=False, cause=None, actor=None)
        self.assertEqual(self.report()["squared_error"], .0625)
        self.assertEqual(f("mission.status", **need)["state"], "ready")
        f("mission.scan", project="garden")
        self.assertEqual(f("record", kind="ticket", id=gap["ticket"])["state"], "cancelled")
        self.observer.send(dict(row, state="reversed", recovery=True, actor="agent", cause="repair",
                                supersedes=row["proof"], proof="3"*64), at=row["at"])
        self.assertEqual(self.report()["squared_error"], .5625)
        self.assertFalse(f("effort.report", project="garden")["grants_execution"])
        self.assertFalse(f("list", kind="reservation"))
        f("metrics.trust", project="garden", producer="independent", expected=3, enabled=False)
        self.assertIsNone(self.report()["squared_error"])

    def test_prior_is_frozen(self):
        f = self.f
        f("effort.start", **self.start)
        f("effort.advance", **dict(self.seal, expected=1))
        second = f("ticket.submit", project="garden", title="Second")["id"]
        item = f("effort.start", **dict(self.start, ticket=second, mark=self.mark(4)))
        self.assertEqual(item["reference"], 8)
        f("effort.advance", **dict(self.seal, expected=1, ticket=second,
                                  build="another", tree="1"*40, mark=self.mark(9)))
        group, = f("effort.report", project="garden")["forecasts"]
        self.assertEqual((group["paired"], group["paired_mae"], group["reference_mae"]), (1, 1, 2))
        self.assertEqual(f("improvement.next", project="garden")["prospective"]["measured"], 2)

    def test_tree_mismatch(self):
        self.f("effort.start", **self.start)
        self.f("effort.advance", **dict(self.seal, expected=1, tree="5"*12+"4"*28))
        self.deliver()
        self.assertEqual(self.report()["delivery"]["state"], "mismatch")
        self.assertIsNone(self.report()["without_recovery"])

    def test_scope(self):
        f = self.f
        f.fail("effort.start", **dict(self.start, probability=True))
        f("effort.start", **self.start)
        f.fail("effort.advance", **dict(self.seal, expected=1, mark=dict(self.mark(5), model="other")))
        f("ticket.revise", ticket=self.ticket, expected=1, changes=dict(value="Changed"))
        self.assertEqual(f.fail("effort.advance", **dict(self.seal, expected=1)), "stale_revision")
        f("effort.abandon", ticket=self.ticket, expected=1)
        self.assertFalse(self.report()["complete"])
        f.fail("effort.start", **dict(self.start, revision=2))

    def test_sessions(self):
        f = self.f
        def log(name, n):
            path = f.home / (name+".jsonl")
            with path.open("a") as sink:
                def append(kind, **data):
                    print(json.dumps(dict(type=kind, payload=data)), file=sink)
                if not path.stat().st_size:
                    append("session_meta", id=name)
                    append("turn_context", model="small")
                    append("message", text="secret-message")
                append("event_msg", type="token_count", info=dict(total_token_usage=dict(
                       input_tokens=n, cached_input_tokens=n//2, output_tokens=n, total_tokens=2*n)))
            return path
        def session(action, path, fail=False, **kw):
            args = [BIN, "session", action, "--ticket", self.ticket, "--file", path]
            for key, val in kw.items():
                args.extend(["--"+key, str(val)])
            p = subprocess.run(args, capture_output=True, text=True, env=dict(os.environ, MW_HOME=str(f.home)),
                               timeout=30)
            self.assertNotIn("secret-message", p.stdout+p.stderr)
            self.assertEqual(bool(p.returncode), fail, p.stderr)
            return p.stderr if fail else json.loads(p.stdout)
        first = log("one", 2)
        session("start", first, revision=1, group="docs", probability=.8, input=8, read=4, output=9)
        log("one", 4)
        self.assertEqual(session("watch", first, seconds=1)["receipts"], 1)
        log("one", 6)
        paused = session("pause", first, summary="Recheck the guide", evidence="guide")
        packet = f("handoff.packet", ticket=self.ticket)
        self.assertNotIn("secret-message", str(packet))
        self.assertEqual(packet["snapshot"]["effort"]["rev"], paused["rev"])
        review = dict(expected=paused["rev"], probability=.25, packet=packet["digest"], kind="correction",
                      summary="The guide needs its own check", evidence="receipt")
        session("resume", first, fail=True, **review)
        second = log("two", 1)
        session("resume", second, fail=True, **dict(review, packet="0"*64))
        session("resume", second, **review)
        log("two", 8)
        session("seal", second, tree=self.seal["tree"], build=self.seal["build"])
        self.deliver()
        result = self.report()
        self.assertEqual(sum(result["actual"].values()), 22)
        self.assertTrue(result["reviews"][0]["challenge"])
        row, = f("effort.report", project="garden")["forecasts"]
        self.assertAlmostEqual(row["review_brier_gain"], .8**2-.25**2)
        self.assertEqual(row["token_mae"], 1)
        self.assertEqual(len(f("handoff.packet", ticket=self.ticket)["snapshot"]["notes"]), 2)


class Discovery(unittest.TestCase):
    def test_uncovered_source(self):
        routes = test_signals.Routes()
        self.addCleanup(routes.doCleanups)
        routes.setUp()
        routes.route("posthog", ["intake"])
        f = routes.f
        f("signals.accept", **routes.signed("posthog", dict(event="private-event", metric="paid")))
        s = test_standing_outcomes.Standing()
        self.addCleanup(s.doCleanups)
        s.setUp()
        f("objective.set", id="visits", **dict(s.base, project="east"))
        candidate, = f("product.discover", project="east")["candidates"]
        self.assertEqual(candidate["same_metric"], ["visits"])
        self.assertNotIn("private-event", str(candidate))
        scope = dict(project="east", id="outcomes")
        f("mission.set", **scope, title="Observe eligible visitors",
          needs=[dict(kind="instrumentation", id="visits", route="posthog", metric="paid")])
        def scan():
            return [a for a in f("mission.scan", project="east")["agent"] if a["kind"] == "instrumentation"]
        gap, = scan()
        self.assertEqual(gap["reason"], "instrumentation_mismatch")
        self.assertEqual(scan()[0]["ticket"], gap["ticket"])
        f("objective.set", id="visits", **dict(s.base, project="east", source="posthog", expected=1))
        self.assertFalse(f("product.discover", project="east")["candidates"])
        self.assertNotEqual(f("mission.status", **scope)["state"], "ready")
        events = [dict(e, source="posthog") for e in s.batch([str(i) for i in range(10)], paid=True)]
        f("objective.record", id="visits", revision=2, events=events)
        self.assertEqual(f("mission.status", **scope)["state"], "ready")
        self.assertFalse(scan())
        self.assertEqual(f("record", kind="ticket", id=gap["ticket"])["state"], "cancelled")


class Routing(unittest.TestCase):
    def setUp(self):
        from helper import Factory
        f = self.f = Factory()
        self.addCleanup(f.close)
        f("project.create", id="garden")
        self.scope = dict(project="garden", id="paired")
        self.args = dict(**self.scope, baseline="large", unit="tokens",
                         train=[dict(case="learnA", group="A", expected=self.outcomes([1, 2])),
                                dict(case="learnB", group="B", expected=self.outcomes([1, 9]))],
                         holdout=[dict(case="later"+g, group=g) for g in "ABC"])

    def outcomes(self, costs, safe=True):
        return dict(small=dict(accepted=True, safe=safe, costs=costs),
                    large=dict(accepted=True, safe=True, costs=[7]))

    def test_frozen_holdout(self):
        f = self.f
        f.fail("routing.fit", **dict(self.args, holdout=self.args["train"]))
        f.fail("routing.fit", **dict(self.args, holdout=[dict(case="learnA", group="B")]))
        plan = f("routing.fit", **self.args)
        f.fail("routing.fit", **self.args)
        self.assertEqual([plan["assignments"]["later"+g]["choice"] for g in "ABC"], ["small","large","large"])
        results = {"later"+g:self.outcomes([2, 3]) for g in "ABC"}
        args = dict(**self.scope, plan=plan["plan"], results=results)
        f.fail("routing.score", **dict(args, results={"laterA":results["laterA"]}))
        f.fail("routing.score", **dict(args, plan="0"*64))
        score = f("routing.score", **args)
        self.assertEqual((score["wins"], score["ties"], score["savings"], score["supported"]), (1,2,2,2))
        self.assertEqual(score["learned"]["repairs"], 1)
        self.assertEqual(score["sign_test"], 1)
        self.assertEqual(score["savings_vs_best_fixed"], -4)
        self.assertEqual(score["best_fixed"], ["small"])
        self.assertEqual(f("routing.study", **self.scope)["summary"], score)
        self.assertFalse(score["grants_execution"])
        f.fail("routing.score", **args)
        self.assertFalse(f("list", kind="choice"))

    def test_cost_cannot_hide_harm(self):
        plan = self.f("routing.fit", **self.args)
        results = {"later"+g:self.outcomes([1], safe=False) for g in "ABC"}
        score = self.f("routing.score", **self.scope, plan=plan["plan"], results=results)
        self.assertIsNone(score["savings"])
        self.assertEqual(score["learned"]["unsafe"], 1)
        self.assertEqual(score["incomparable"], 1)
