"""Agent feedback using public operations and loopback fixtures only."""
import hashlib
import json
import subprocess
import sys
import unittest
from helper import Factory, ROOT
import test_capabilities
import test_signals
import test_standing_outcomes
from test_control import patch, repo


class Feedback(unittest.TestCase):
    def setUp(self):
        self.f = f = Factory()
        self.addCleanup(f.close)
        repo(f.home / "site", {"guide": "old\n"})
        f("project.adopt", id="garden", repos=dict(site=str(f.home / "site")), policy={"static_only": True})
        self.t = f("ticket.submit", project="garden", title="Guide", authorized=True,
                   acceptance=["Heading changed"], verification={"Heading changed": dict(path="site/guide", equals="new\n")},
                   scope=["site/guide"], edits=[patch("guide", "old\n", "new\n")])
        self.req = dict(ticket=self.t["id"])
        self.plan = dict(**self.req, revision=self.t["rev"], profile="offline",
                         probability=.8, tokens=dict(input=6, output=4))

    def test_prediction(self):
        f = self.f
        f("feedback.plan", **self.plan)
        self.assertEqual(f.fail("feedback.plan", **self.plan), "stale_revision")
        t = f("run", **self.req)
        self.assertEqual(t["state"], "completed", t)
        self.assertEqual(f.fail("feedback.plan", **dict(self.plan, revision=t["rev"])), "invalid_prediction")
        report = f("feedback.report", project="garden")
        row, = report["forecasts"]
        self.assertAlmostEqual(row["brier"], .04)
        self.assertEqual(row["planner_mae"], 10)  # The offline patch worker explicitly reports zero.
        r, = f("list", kind="reservation")
        f("cost.usage", attempt=r["id"], source="late", usage=dict(input=7, output=6))
        row, = f("feedback.report", project="garden")["forecasts"]
        self.assertEqual((row["planner_mae"], row["underestimates"]), (3, 1))
        detail = f("feedback.report", project="garden", **self.req)["execution"]
        self.assertEqual(detail["error"], 3)
        self.assertEqual(detail["observed_tokens"], 13)
        self.assertTrue(detail["first_pass"])
        self.assertEqual(detail["recommendation"]["probability"], .8)
        f("project.create", id="other")
        self.assertEqual(f.fail("feedback.report", project="other", **self.req), "wrong_project")
        self.assertEqual(f("cost.results", **self.req)["external"]["receipts"], 0)

    def test_unconfirmed(self):
        f = self.f
        f("feedback.plan", **self.plan)
        self.assertIsNone(f("feedback.report", project="garden", **self.req)["execution"])
        f("claim", **self.req)
        detail = f("feedback.report", project="garden", **self.req)["execution"]
        self.assertEqual(detail["excluded"], "pending_or_unused")
        self.assertIsNone(detail["first_pass"])
        self.assertIsNone(detail["observed_tokens"])
        self.assertIsNone(detail["squared_error"])

    def test_external_intervals(self):
        f = self.f
        stream = "b"*64
        a = dict(**self.req, stage="plan", stream=stream, model="small",
                 start=dict(input=8, output=2), end=dict(input=10, output=5))
        one = f("feedback.usage", **a)
        self.assertEqual(one, f("feedback.usage", **a))
        other = f("ticket.submit", project="garden", title="Another")
        for change in [dict(ticket=other["id"]), dict(start=dict(input=9, output=4)),
                       dict(end=dict(input=11, output=6))]:
            self.assertEqual(f.fail("feedback.usage", **dict(a, **change)), "interval_conflict")
        self.assertEqual(f.fail("feedback.usage", **dict(a, start=dict(input=11, output=0))), "invalid_interval")
        f("feedback.usage", **dict(a, start=a["end"], end=dict(input=14, output=6)))
        totals = f("cost.results", **self.req)
        self.assertEqual(totals["external"]["measured"], dict(input=6, output=4))
        self.assertIsNone(totals["external"]["api_equivalent"])
        self.assertEqual(totals["attempts"], 0)
        self.assertFalse(f("list", kind="reservation"))

    def test_local_counter(self):
        path = self.f.home / "test.jsonl"
        mark = self.f.home / "start.json"
        command = [sys.executable, "-IB", ROOT/"scripts/agent_usage.py", path]

        def append(kind, **payload):
            with path.open("a") as sink:
                print(json.dumps(dict(type=kind, payload=payload)), file=sink)

        def token(n):
            append("event_msg", type="token_count", info=dict(total_token_usage=dict(
                input_tokens=n, cached_input_tokens=n//2, output_tokens=n, total_tokens=2*n)))

        append("session_meta", id="private-id")
        append("turn_context", model="test")
        append("message", text="private-content")
        token(10)
        mark.write_bytes(subprocess.check_output(command))
        command.extend(["--since", mark, "--ticket", self.t["id"], "--stage", "review"])
        token(20)
        data = subprocess.check_output(command)
        self.assertNotIn(b"private", data)
        result = self.f("feedback.usage", **json.loads(data))
        self.assertEqual(result["tokens"], dict(input=5, read=5, output=10))
        append("turn_context", model="other")
        token(30)
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)

    def test_coverage(self):
        f = self.f
        mission = dict(project="garden", id="evidence")
        f("mission.set", **mission, title="Keep evidence", needs=[dict(kind="feedback", id="handoff", sample=1)])
        self.assertEqual(f("mission.status", **mission)["state"], "unknown")
        t = f("run", **self.req)
        gap, = [r for r in f("mission.scan", project="garden")["agent"] if r["kind"] == "feedback"]
        self.assertEqual(gap["reason"], "feedback_missing")
        f("handoff.note", **self.req, revision=t["rev"], kind="observation", summary="Read back guide",
          evidence=[t["candidate"]], session="first")
        self.assertEqual(f("mission.status", **mission)["state"], "ready")
        self.assertEqual(f("improvement.next", project="garden")["recent_implementation"]["handoff"], 1)

    def test_snapshot(self):
        f = self.f
        args = dict(**self.req, session="first", kind="decision", summary="Prefer a reversible repair",
                    evidence=["check1"], revision=1)
        before = f("handoff.packet", **self.req)
        for _ in range(2):
            f("handoff.note", **args)
        after = f("handoff.packet", **self.req)
        self.assertNotEqual(before["digest"], after["digest"])
        self.assertEqual(len(after["snapshot"]["notes"]), 1)
        self.assertFalse(after["grants_execution"])
        self.assertNotIn("edits", after["snapshot"])
        self.assertEqual(f.fail("handoff.note", **dict(args, revision=3)), "stale_revision")
        self.assertNotIn("untrusted_handoff", f("context", **self.req)["knowledge"])
        f("handoff.note", **dict(args, share=True, summary="Check the saved receipt"))
        shared, = f("context", **self.req)["knowledge"]["untrusted_handoff"]
        self.assertEqual(shared["summary"], "Check the saved receipt")
        self.assertNotIn("session", shared)
        f("ticket.revise", **self.req, expected=1, changes=dict(value="Different scope"))
        self.assertNotIn("untrusted_handoff", f("context", **self.req)["knowledge"])


class Paths(unittest.TestCase):
    def test_discover_signal(self):
        r = test_signals.Routes()
        self.addCleanup(r.doCleanups)
        r.setUp()
        r.route("posthog", ["intake"])
        click = r.signed("posthog", dict(event="private-event", metric="login"))
        r.f("signals.accept", **click)
        report = r.f("product.discover", project="east")
        self.assertEqual(report["candidates"][0]["metric"], "login")
        self.assertNotIn("private-event", str(report))
        self.assertFalse(r.f("list", kind="ticket"))

    def test_observed_path(self):
        for tracker in ("jira", "linear"):
            with self.subTest(tracker=tracker):
                routes = test_signals.Routes()
                self.addCleanup(routes.doCleanups)
                routes.setUp()
                signer = test_capabilities.Capabilities()
                self.addCleanup(signer.doCleanups)
                signer.setUp()
                f = routes.f
                routes.route(tracker, ["sync"], hosted=True)
                scope = dict(id="incident", environment="test")
                mission = dict(project="east", id="alert")
                f("mission.set", **mission, title="Source to ticket", needs=[dict(kind="path", **scope)])
                f("integrations.sync", id=tracker)

                def check():
                    return f("mission.status", **mission)["missions"][0]["checks"][0]

                self.assertEqual(check()["reason"], "path_unverified")
                gap = next(r for r in f("mission.scan", project="east")["agent"] if r["kind"] == "path")
                self.assertFalse(f("record", kind="ticket", id=gap["ticket"])["authorized"])
                binding = f("capability.bind", project="east", **scope, source=signer.src)
                f("capability.observe", **signer.observation(binding))
                self.assertEqual(check()["reason"], "path_unverified")
                link, = f("list", kind="source")
                witness = dict(tracker=tracker, revision=f("record", kind="route", id=tracker)["rev"],
                               source=link["id"], event=hashlib.sha256(b"canary").hexdigest(),
                               matches=1, deduplicated=True, filtered=True)
                for i, (change, reason) in enumerate([
                    (dict(source="0"*64), "path_unlinked"), (dict(matches=2), "path_control_failed"),
                    (dict(filtered=False), "path_control_failed"), (dict(revision=99), "path_changed"),
                    ({}, "path_observed")], start=2):
                    f("capability.observe", **signer.observation(binding, i, delivery=dict(witness, **change)))
                    self.assertEqual(check()["reason"], reason)
                self.assertEqual(check()["evidence"]["linked_ticket"], link["ticket"])
                f("mission.scan", project="east")
                self.assertEqual(f("record", kind="ticket", id=gap["ticket"])["state"], "cancelled")
                f("capability.observe", **signer.observation(binding, 7, "denied"))
                self.assertEqual(check()["owner"], "human")

    def test_population(self):
        s = test_standing_outcomes.Standing()
        self.addCleanup(s.doCleanups)
        s.setUp()
        s.define()
        s.define("speed", **s.duration)
        s.send(s.batch([str(i) for i in range(10)]))
        s.send([s.event("0", "duration", amount=2)], "speed")
        need = dict(kind="proxy", id="speed", outcome="visits")
        s.f("mission.set", project="shop", id="align", title="Verify completion", needs=[need])

        def check():
            return s.f("product.discover", project="shop")["comparisons"][0]

        self.assertEqual(check()["reason"], "proxy_population_gap")
        self.assertEqual(check()["evidence"]["only_outcome"], 9)
        s.send([s.event(str(i), "duration", amount=2) for i in range(1,10)], "speed")
        self.assertEqual(check()["reason"], "proxy_divergence")
        report = s.f("mission.scan", project="shop")
        gap, = [r for r in report["agent"] if r["kind"] == "proxy"]
        self.assertEqual(gap["reason"], "proxy_divergence")
        s.send([s.event(str(i), "paid", age=290) for i in range(10)])
        self.assertEqual(check()["reason"], "proxy_observed")
        s.f("mission.scan", project="shop")
        self.assertEqual(s.f("record", kind="ticket", id=gap["ticket"])["state"], "cancelled")
