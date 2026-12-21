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


class ReleaseEvidence(unittest.TestCase):
    """The authorizing controller and the observer have different keys and state."""

    def setUp(self):
        import time
        f = self.f = Factory()
        self.addCleanup(f.close)
        f("project.create", id="garden", missions=[dict(id="learn", title="Learn", needs=[dict(kind="factory")])])
        self.key = f.home / "observer"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", self.key], check=True)
        public = subprocess.check_output(["openssl", "pkey", "-in", self.key, "-pubout"], text=True)
        self.at = int(time.time()) - 30
        self.page = dict(schema=1, source="evidence", producer="independent", recipient=f("status")["instance"]["uuid"],
                         project="garden", sequence=1, prior=None, at=self.at, complete=True)
        self.row = dict(kind="delivery", at=self.at, work="8"*64, release="4"*40,
                        verify=dict(tree="5"*40, artifact="6"*64, proof="1"*64),
                        readback=dict(tree="5"*40, artifact="6"*64, proof="2"*64),
                        state="delivered", recovery=True, actor="agent", human=None, cause="test", proof="9"*64)
        self.pin = dict(project="garden", producer="independent", source="evidence", public=public, expected=0)
        f("metrics.trust", **self.pin)

    def sign(self, *rows, **change):
        import base64
        body = dict(self.page, events=rows)
        body.update(change)
        msg = self.f.home / "data.json"
        msg.write_text(json.dumps(body, sort_keys=True, separators=(",", ":")))
        sig = subprocess.check_output(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", self.key, "-in", msg])
        return dict(project="garden", envelope=dict(payload=body, signature=base64.b64encode(sig).decode()))

    def send(self, *rows, **change):
        receipt = self.f("metrics.import", **self.sign(*rows, **change))
        self.page.update(prior=receipt["ack"], sequence=receipt["sequence"]+1)
        return receipt

    def status(self):
        return {item["reason"]:item["evidence"] for item in
                self.f("mission.status", project="garden")["missions"][0]["checks"]}

    def test_observer_tool(self):
        cmd = [sys.executable, "-IB", ROOT / "scripts/evidence_page.py", "--key", self.key,
               "--producer", "independent", "--recipient", self.page["recipient"], "--project", "garden"]
        raw = json.dumps([self.row])
        def submit(args, data):
            proc = subprocess.run(cmd + args, input=data, capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return self.f("metrics.import", **json.loads(proc.stdout))
        first = submit(["--sequence", "1"], raw)
        self.assertFalse(first["complete"])
        self.assertIn("delivery_evidence_missing", self.status())
        second = submit(["--sequence", "2", "--prior", first["ack"], "--complete"], raw)
        self.assertEqual(second["duplicates"], 1)
        self.assertNotIn("delivery_evidence_missing", self.status())
        def rejected(data):
            proc = subprocess.run(cmd + ["--sequence", "1"], input=data, capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(proc.stdout)
        rejected(json.dumps([dict(self.row, raw="private")]))
        self.key.chmod(0o644)
        rejected(raw)

    def test_delivery_lifecycle(self):
        f = self.f
        self.assertIn("delivery_evidence_missing", self.status())
        first = self.sign(self.row)
        self.assertEqual(self.send(self.row)["accepted"], 1)
        self.assertEqual(f("metrics.import", **first)["accepted"], 0)
        self.assertEqual(self.send(self.row)["duplicates"], 1)
        checks = self.status()
        self.assertNotIn("delivery_evidence_missing", checks)
        self.assertIn("verification_coverage", checks)
        self.assertIn("improvement_coverage", checks)
        data = checks["factory_observations"]
        self.assertEqual((data["verified_outcomes"], data["native_verified_outcomes"]), (1, 0))
        self.assertIsNone(data["cost"]["outcomes_per_usd"])
        got = f("improvement.next", project="garden")
        group = got["independent"]["deliveries"]
        self.assertEqual((group["verified"], group["recovered"], group["human_unknown"]), (1, 1, 1))
        self.assertFalse(got["grants_execution"])
        rescue = next(x for x in got["signals"] if x["metric"]=="release.recovered")
        fact = f("metrics.explain", project="garden", ref=rescue["ref"])["observation"]
        self.assertEqual(fact["tags"]["actor"], "agent")
        self.assertEqual(fact["amount"], 1)
        self.assertFalse(f("list", kind="ticket"))
        reversed_row = dict(self.row, state="reversed", proof="3"*64, supersedes=self.row["proof"])
        self.send(reversed_row)
        self.assertIn("delivery_evidence_missing", self.status())
        self.assertEqual(f("metrics.query", project="garden", metric="release.verified")["stats"]["total"], 0)
        self.f.fail("metrics.import", **self.sign(self.row))

    def test_boundaries(self):
        f = self.f
        wrong = dict(self.row, readback=dict(self.row["readback"], tree="0"*40))
        for page in [self.sign(self.row, recipient="other"), self.sign(self.row, prior="b"*64),
                     self.sign(self.row, wrong), self.sign(dict(self.row, readback=self.row["verify"])),
                     self.sign(dict(self.row, actor="human", human=False)),
                     self.sign(dict(self.row, raw="log")), self.sign(self.row, at=self.at-10)]:
            f.fail("metrics.import", **page)
        modified = self.sign(self.row)
        modified["envelope"]["payload"]["complete"] = False
        self.assertEqual(f.fail("metrics.import", **modified), "invalid_signature")
        self.assertIn("delivery_evidence_missing", self.status())
        self.send(self.row, complete=False)
        self.assertIn("delivery_evidence_missing", self.status())
        self.send()
        self.assertNotIn("delivery_evidence_missing", self.status())
        f("metrics.trust", project="garden", producer="independent", enabled=False, expected=3)
        self.assertIn("delivery_evidence_missing", self.status())
        self.assertIn("observer_disabled", f("metrics.query", project="garden", metric="release.verified")["gaps"])
        f.fail("metrics.import", **self.sign())

    def test_duplicate_credit_and_invalid_changes(self):
        f = self.f
        self.send(self.row)
        f.fail("metrics.import", **self.sign(dict(self.row, work="a"*64)))
        f.fail("metrics.import", **self.sign(dict(self.row, release="other", proof="7"*64,
                                                supersedes=self.row["proof"])))
        f.fail("metrics.import", **self.sign(*([self.row]*101)))
        f.fail("metrics.import", **self.sign(dict(self.row, proof="private-text")))
        f.fail("metrics.import", **self.sign(dict(self.row, human=0)))
        self.assertEqual(self.status()["factory_observations"]["verified_outcomes"], 1)

    def test_native_work_has_precedence(self):
        f = self.f
        t = f("ticket.submit", project="garden", title="Check a claim", acceptance=["Reviewed"])
        work = hashlib.sha256(json.dumps(["garden", t["id"]], separators=(",", ":")).encode()).hexdigest()
        local = dict(self.row, work=work, release="overlap")
        self.send(local)
        self.assertIn("delivery_evidence_missing", self.status())
        self.assertEqual(self.status()["factory_observations"]["independent"]["additional_verified"], 0)

    def test_expired_observation(self):
        self.f("metrics.trust", **dict(self.pin, freshness=60, expected=1))
        past = self.at - 100
        self.send(dict(self.row, at=past), at=past)
        self.assertIn("delivery_evidence_missing", self.status())
        self.assertEqual(self.status()["factory_observations"]["independent"]["verified"], 1)

    def test_observed_by_two_installations(self):
        f, g = self.f, Factory()
        self.addCleanup(g.close)
        g("project.create", id="garden")
        peer = f("metrics.identity")
        dest = g("metrics.identity")["producer"]
        metrics = ["release.verified", "decision.unsafe"]
        policy = dict(project="garden", expected=0, metrics=metrics)
        f("metrics.share", recipient=dest, **policy)
        g("metrics.trust", source="factory", **peer, **policy)
        g("metrics.trust", **self.pin)
        case = dict(kind="decision", study="confidential", design="agent", case="c"*64,
                    at=self.at, truth="defective", baseline="block", candidate="allow", proof="d"*64)
        g("metrics.import", **self.sign(self.row, case, recipient=dest))
        self.send(self.row, case)
        page = f("metrics.export", project="garden", recipient=dest)
        self.assertNotIn("confidential", json.dumps(page))
        ack = g("metrics.import", project="garden", envelope=page)
        for metric, n in zip(metrics, (1, 2)):
            report = g("metrics.query", project="garden", metric=metric, scope="client")
            self.assertEqual((report["duplicates"], report["stats"]["observed"]), (n, n))
            self.assertEqual(report["stats"]["total"], 1)
        self.send(dict(self.row, state="reversed", proof="f"*64, supersedes=self.row["proof"]))
        correction = f("metrics.export", project="garden", recipient=dest, ack=ack["ack"])
        g("metrics.import", project="garden", envelope=correction)
        report = g("metrics.query", project="garden", metric=metrics[0], scope="client")
        self.assertEqual(report["conflicts"], 1)
        self.assertFalse(report["complete"])
        self.assertIsNone(report["stats"]["total"])

    def test_client_conflicting_identities(self):
        f, g = self.f, Factory()
        self.addCleanup(g.close)
        g("project.create", id="garden")
        peer = f("metrics.identity")
        dest = g("metrics.identity")["producer"]
        names = ["release.verified", "decision.caught", "decision.wrong_hold", "decision.unsafe"]
        policy = dict(project="garden", expected=0, metrics=names)
        f("metrics.share", recipient=dest, **policy)
        g("metrics.trust", source="factory", **peer, **policy)
        g("metrics.trust", **dict(self.pin, producer="second-observer"))
        case = dict(kind="decision", study="sample", design="agent", case="c"*64,
                    at=self.at, truth="defective", baseline="block", candidate="allow", proof="d"*64)
        good = dict(self.row, work="2"*64, release="another", proof="7"*64)
        g("metrics.import", **self.sign(dict(self.row, work="1"*64), dict(case, truth="valid"), good,
                                        recipient=dest, producer="second-observer"))
        self.send(self.row, case, good)
        page = f("metrics.export", project="garden", recipient=dest)
        g("metrics.import", project="garden", envelope=page)
        for name in names:
            data = g("metrics.query", project="garden", metric=name, scope="client")
            self.assertEqual(data["conflicts"], 2, name)
            self.assertFalse(data["complete"])
            self.assertEqual(data["stats"]["observed"], int(name == "release.verified"))
        data = f("metrics.query", project="garden", metric="decision.wrong_hold")
        self.assertEqual((data["stats"]["observed"], data["stats"]["missing"]), (0, 0))

    def test_reversal_requires_recovery_evidence(self):
        row = dict(self.row, state="reversed", recovery=False, actor=None, cause=None)
        self.f.fail("metrics.import", **self.sign(row))
        self.f.fail("metrics.import", **self.sign(dict(row, recovery=None)))
        self.send(dict(row, recovery=True, actor="unknown", cause="rollback"))
        delivery = self.status()["factory_observations"]["independent"]
        self.assertEqual((delivery["verified"], delivery["reversed"], delivery["recovered"]), (0, 1, 1))

    def test_incomplete_evidence_on_mcp(self):
        import test_quality_mcp
        self.send(self.row, complete=False)
        calls = [("tools/call", dict(name="improvement_next", arguments={}))]
        reply = test_quality_mcp.QualityTools().exchange(self.f, calls)[3]["result"]["structuredContent"]
        self.assertFalse(reply["grants_execution"])
        evidence = reply["independent"]
        self.assertEqual(evidence["incomplete_sources"], 1)
        self.assertEqual(evidence["deliveries"]["current_verified"], 0)

    def test_paired_decisions(self):
        f = self.f
        def case(i, truth, baseline, candidate, design="agent"):
            return dict(kind="decision", study="blind1", design=design, case=f"{i:064x}",
                        at=self.at, truth=truth, baseline=baseline, candidate=candidate, proof=f"{i+100:064x}")
        rows = [case(1,"defective","investigate","block"),case(2,"defective","block","allow"),
                case(3,"valid","allow","block"),case(4,"valid","investigate","allow"),
                case(5,"valid","allow","investigate","control")]
        f.fail("metrics.import", **self.sign(dict(rows[0], truth="maybe")))
        self.send(*rows)
        got = f("feedback.report", project="garden")["independent"]
        trial, = [x for x in got["studies"] if x["design"]=="agent"]
        self.assertEqual((trial["defective"],trial["valid"]), (2,2))
        self.assertEqual(trial["baseline"]["deferred"], 2)
        self.assertEqual(trial["baseline"]["deferred_valid"], 1)
        self.assertEqual(trial["baseline"]["deferred_defective"], 1)
        self.assertEqual(trial["candidate"]["allowed_valid"], 1)
        self.assertIn(trial, self.status()["factory_observations"]["independent_studies"])
        self.assertEqual((trial["candidate"]["caught"], trial["candidate"]["unsafe"],
                          trial["candidate"]["wrong_hold"]), (1,1,1))
        self.assertEqual(len(got["studies"]), 2)
        self.assertIn("verification_coverage", self.status())
        self.assertEqual(f("improvement.next",project="garden",since=self.at+1)["independent"]["studies"], [])
        self.assertEqual(self.send(*rows)["accepted"], 0)
        f.fail("metrics.import", **self.sign(dict(rows[0],candidate="allow")))
        f("project.create", id="second")
        self.assertEqual(f("improvement.next",project="second")["independent"]["studies"], [])
