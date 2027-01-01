"""An operator may explicitly budget another review attempt on the original ticket."""

import unittest

from helper import Factory
from test_control import git, patch, repo


class AttemptRevision(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        root = self.f.home / "source"
        repo(root, {"readme": "one\n"})
        self.project = self.f("project.adopt", id="docs", branch="main", repos={"site": str(root)},
                              policy=dict(static_only=True))
        self.args = dict(project="docs", title="Revise heading", scope=["site/readme"],
                         verification={"Heading says two": {"path": "site/readme", "equals": "two\n"}},
                         acceptance=["Heading says two"], edits=[{"site": patch("readme", "one\n", "two\n")}])

    def test_review_resumes_from_checkpoint_with_prior_usage(self):
        f = self.f
        t = f("ticket.submit", **self.args, authorized=True, max_attempts=1)
        key = dict(ticket=t["id"])
        first = f("run", **key, until="commit")
        self.assertEqual(first["state"], "verifying")
        self.assertEqual(f.fail("ticket.revise", **key, expected=first["rev"], changes=dict(max_attempts=2)),
                         "active_or_complete")
        f("ticket.hold", **key, expected=first["rev"], hold=True)
        f("recover")
        held = f("status", **key)
        self.assertTrue(held["checkpoint"])
        self.assertIn("attempt_limit", f("explain", **key)["reasons"])
        receipts = f("list", kind="receipt")
        self.assertTrue(receipts)
        revised = f("ticket.revise", **key, expected=held["rev"], changes=dict(max_attempts=2, edits=[]))
        self.assertEqual(revised["tries"], 1)
        for field in ("hold", "checkpoint", "budget", "authorized"):
            self.assertEqual(revised[field], held[field])
        self.assertEqual(f("list", kind="receipt"), receipts)
        self.assertEqual(f.fail("claim", **key), "ineligible")
        f("ticket.hold", **key, expected=revised["rev"], hold=False)
        second = f("run", **key, until="commit")
        self.assertEqual((second["tries"], second["state"]), (2, "verifying"))
        self.assertIn("attempt_limit", f("explain", **key)["reasons"])

    def test_limit_is_an_integer_and_does_not_grant_authority(self):
        f = self.f
        t = f("ticket.submit", **self.args)
        key = dict(ticket=t["id"], expected=t["rev"])
        for n in (0, 13, "2", 1.5, True):
            with self.subTest(n=n):
                self.assertEqual(f.fail("ticket.submit", **self.args, max_attempts=n), "bounds")
                self.assertEqual(f.fail("ticket.revise", **key, changes=dict(max_attempts=n)), "bounds")
        self.assertFalse(f("ticket.revise", **key, changes=dict(max_attempts=12))["authorized"])
        self.assertEqual(f.fail("ticket.revise", **key, changes=dict(max_attempts=3)), "stale_revision")

    def test_release_attempts_remain_pinned(self):
        f = self.f
        release = f("release.request", id="SHIP-1", project="docs", expected=self.project["rev"],
                    pins={"site": git(self.f.home / "source", "rev-parse", "HEAD")}, authorized=True)
        self.assertEqual(f.fail("ticket.revise", ticket=release["id"], expected=release["rev"],
                                changes=dict(max_attempts=2)), "protected")


class InterruptedVerification(unittest.TestCase):
    def setUp(self):
        import sys
        import tempfile
        from pathlib import Path
        from helper import ROOT

        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.pop, 0)
        from core import Context

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.c = c = Context(root / "home", "initial", True)
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        repo(root / "src", {"readme": "one\n"})
        c.call("project.adopt", dict(id="docs", repos={"site": str(root / "src")}, policy=dict(static_only=True)))
        t = c.call("ticket.submit", dict(id="DOC-1", project="docs", title="Update heading", authorized=True,
                   scope=["site/readme"], acceptance=["Heading"],
                   verification={"Heading": dict(path="site/readme", equals="two\n")},
                   edits=[dict(site=patch("readme", "one\n", "two\n"))]))
        self.key = dict(ticket=t["id"])
        self.ticket = c.call("run", dict(self.key, until="commit"))

    def interrupt(self):
        from unittest.mock import patch as mock
        import delivery_scope

        c, t = self.c, self.ticket
        with mock.object(delivery_scope, "execute", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                c.call("check.run", dict(candidate=t["candidate"]))
        proof = c.need("proof", t["candidate"])
        self.assertEqual(proof["state"], "running")
        self.assertFalse(proof["passed"])
        self.assertIsNone(c.get("verification", proof["run"]))
        return proof

    def test_suspended_check_preserves_failed_status_and_can_be_retried(self):
        c, t = self.c, self.ticket
        proof = self.interrupt()
        c.call("ticket.hold", dict(self.key, expected=t["rev"], hold=True))
        c.call("recover", {})
        suspended = c.need("ticket", t["id"])
        self.assertEqual(suspended["state"], "suspended")
        self.assertTrue(suspended["hold"])
        self.assertEqual(suspended["tries"], 1)
        stopped = c.need("proof", t["candidate"])
        self.assertEqual(stopped["state"], "interrupted")
        self.assertFalse(stopped["passed"])
        self.assertEqual(stopped["run"], proof["run"])
        self.assertNotIn("tests", stopped)
        self.assertNotIn("manifest", stopped)
        failure = c.call("context", self.key)["prior_failure"]
        self.assertEqual(failure["run"], proof["run"])
        self.assertEqual(failure["failures"], [])
        c.call("recover", {})
        self.assertEqual(c.need("proof", t["candidate"]), stopped)
        revised = c.call("ticket.revise", dict(self.key, expected=suspended["rev"], changes=dict(edits=[])))
        self.assertTrue(revised["hold"])
        c.call("ticket.hold", dict(self.key, expected=revised["rev"], hold=False))
        second = c.call("run", dict(self.key, until="commit"))
        self.assertEqual(second["tries"], 2)
        self.assertNotEqual(second["candidate"], t["candidate"])

    def test_live_proof_retains_its_slot(self):
        c, t = self.c, self.ticket
        proof = self.interrupt()
        c.call("recover", {})
        self.assertEqual(c.need("proof", t["candidate"]), proof)
        self.assertIsNone(c.call("context", self.key)["prior_failure"])
        self.assertEqual(c.need("ticket", t["id"])["attempt"], t["attempt"])

    def test_late_verifier_cannot_replace_the_interruption(self):
        from unittest.mock import patch as mock
        import delivery_scope
        from core import Context, Error

        c, t = self.c, self.ticket

        def revoke(*args):
            other = Context(c.home, "suspend")
            try:
                other.call("ticket.hold", dict(self.key, expected=t["rev"], hold=True))
                other.call("recover", {})
                other.unlock()
            finally:
                other.db.close()
                other._writer_lock.close()

        with mock.object(delivery_scope, "execute", side_effect=revoke):
            with self.assertRaisesRegex(Error, "superseded"):
                c.call("check.run", dict(candidate=t["candidate"]))
        current = c.need("proof", t["candidate"])
        self.assertEqual(current["state"], "interrupted")
        self.assertFalse(current["passed"])
        rows = c.call("check.show", dict(candidate=t["candidate"]))
        self.assertEqual([(r["id"], r["state"]) for r in rows], [(current["run"], "interrupted")])

    def test_legacy_interruption_has_no_test_results(self):
        c, t = self.c, self.ticket
        proof = self.interrupt()
        c.put("proof", proof["id"], dict(proof, state="interrupted"))
        failure = c.call("context", self.key)["prior_failure"]
        self.assertEqual(failure, dict(candidate=t["candidate"], run=proof["run"], reason="interrupted", failures=[]))
        self.assertFalse(c.all("verification"))

    def test_stale_tracker_stops_check_without_a_verdict(self):
        from core import now, digest
        c, t = self.c, self.ticket
        project = c.need("project", t["project"])
        # Install a tracker fixture and claim a linked ticket under the current revision.
        c.call("ticket.cancel", dict(self.key, expected=t["rev"], reason="switch fixture"))
        c.put("project", project["id"], dict(project, tracker="source"))
        c.put("route", "source", dict(project=project["id"], enabled=True, actions=["sync"]))
        c.put("sync", "source", dict(complete=True))
        second = c.call("ticket.submit", dict(id="DOC-2", project="docs", title="Update heading", authorized=True,
                        scope=t["scope"], acceptance=t["acceptance"], verification=t["verification"], edits=t["edits"]))
        link = "source/2"
        c.put("ticket", second["id"], dict(second, external=link, tracker_revision="a"))
        c.put("source", digest([project["id"], link]),
              dict(route="source", ticket=second["id"], revision="a"))
        self.key = dict(ticket=second["id"])
        self.ticket = c.call("run", dict(self.key, until="commit"))
        proof = self.interrupt()
        from unittest.mock import patch as mock
        with mock("work.now", return_value=now() + 301):
            self.assertIn("tracker_incomplete", c.call("explain", self.key)["reasons"])
            c.call("recover", {})
        self.assertEqual(c.need("ticket", second["id"])["state"], "suspended")
        self.assertEqual(c.need("proof", proof["id"])["state"], "interrupted")
        self.assertFalse(c.need("verification", proof["run"])["passed"])

    def test_operator_reconciles_only_an_abandoned_local_run(self):
        from unittest.mock import patch as mock
        c, t = self.c, self.ticket
        proof = self.interrupt()
        with mock("work.interrupt_check"):
            c.call("ticket.hold", dict(self.key, expected=t["rev"], hold=True))
            c.call("recover", {})
        prior = c.need("ticket", t["id"])
        attempt = c.need("attempt", t["attempt"])
        c.call("recover", {})
        self.assertEqual(c.need("proof", proof["id"]), proof)
        with mock("work.os.kill", side_effect=PermissionError):  # The process belongs to somebody else.
            c.call("recover", {})
        self.assertEqual(c.need("proof", proof["id"]), proof)
        with mock("work.alive", return_value=False):
            c.call("recover", {})
            c.call("recover", {})
        after = c.need("proof", proof["id"])
        self.assertEqual(after["state"], "interrupted")
        self.assertFalse(after["passed"])
        self.assertEqual(after["rev"], proof["rev"] + 1)
        self.assertEqual(c.need("ticket", t["id"]), prior)
        self.assertEqual(c.need("attempt", t["attempt"]), attempt)

    def test_legacy_recovery_keeps_ambiguous_owners(self):
        from unittest.mock import patch as mock

        c, t = self.c, self.ticket
        proof = self.interrupt()
        with mock("work.interrupt_check"):
            c.call("ticket.hold", dict(self.key, expected=t["rev"], hold=True))
            c.call("recover", {})
        slot = c.need("attempt", t["attempt"])
        for change in (dict(driver=None), dict(driver=0), dict(worker="remote"), dict(launching=True)):
            with self.subTest(change=change), mock("work.alive", return_value=False):
                c.put("attempt", slot["id"], dict(slot, **change))
                c.call("recover", {})
                self.assertEqual(c.need("proof", proof["id"]), proof)
                self.assertFalse(c.all("verification"))

    def test_legacy_recovery_after_revision_preserves_new_intent(self):
        from unittest.mock import patch as mock

        c, t = self.c, self.ticket
        proof = self.interrupt()
        with mock("work.interrupt_check"):
            c.call("ticket.hold", dict(self.key, expected=t["rev"], hold=True))
            c.call("recover", {})
        prior = c.need("ticket", t["id"])
        current = c.call("ticket.revise", dict(self.key, expected=prior["rev"], changes=dict(checkpoint=None)))
        self.assertEqual(current["state"], "refined")
        self.assertEqual(current["last_attempt"], t["attempt"])
        with mock("work.alive", return_value=False):
            c.call("recover", {})
        self.assertEqual(c.need("ticket", t["id"]), current)
        self.assertEqual(c.need("proof", proof["id"])["state"], "interrupted")
        self.assertFalse(c.need("verification", proof["run"])["passed"])

    def test_finishing_a_direct_check_without_a_candidate_pointer(self):
        c, t = self.c, self.ticket
        # Like commission, the caller checks the exact candidate directly.
        cid = self.direct()
        pending = self.direct_interruption(cid)
        t = c.need("ticket", t["id"])
        self.assertEqual(pending["state"], "running")
        c.call("recover", {})
        self.assertEqual(c.need("proof", cid), pending)
        c.call("ticket.hold", dict(self.key, expected=t["rev"], hold=True))
        c.call("recover", {})
        stopped = c.need("proof", cid)
        self.assertEqual(stopped["state"], "interrupted")
        self.assertEqual(stopped["run"], pending["run"])
        self.assertFalse(c.need("verification", stopped["run"])["passed"])
        self.assertNotIn("candidate", c.need("ticket", t["id"]))
        c.call("recover", {})
        self.assertEqual(c.need("proof", cid), stopped)

    def test_finish_does_not_take_another_attempts_checks(self):
        c, t = self.c, self.ticket
        proof = self.interrupt()
        prior = c.need("candidate", t["candidate"])
        for i, change in enumerate((dict(attempt="other"), dict(ticket="other"))):
            cid = "unrelated-" + str(i)
            c.put("candidate", cid, dict(prior, **change))
            c.put("proof", cid, dict(proof, candidate=cid, run="run-" + cid))
        c.call("ticket.hold", dict(self.key, expected=t["rev"], hold=True))
        c.call("recover", {})
        self.assertEqual(c.need("proof", t["candidate"])["state"], "interrupted")
        for i in (0, 1):
            cid = "unrelated-" + str(i)
            self.assertEqual(c.need("proof", cid)["state"], "running")
            self.assertIsNone(c.get("verification", "run-" + cid))

    def direct(self):
        c, t = self.c, self.ticket
        direct = dict(t, state="planning")
        direct.pop("candidate")
        c.put("ticket", t["id"], direct)
        return t["candidate"]

    def direct_interruption(self, cid):
        from unittest.mock import patch as mock
        import delivery_scope
        with mock.object(delivery_scope, "execute", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.c.call("check.run", dict(candidate=cid))
        return self.c.need("proof", cid)

    def test_two_direct_candidates_finish_and_retry_cannot_replace_them(self):
        from pathlib import Path
        from unittest.mock import patch as mock
        import delivery
        from core import now, Error

        c, t = self.c, self.ticket
        first = self.direct_interruption(self.direct())
        workspace = c.need("workspace", t["attempt"])
        (Path(workspace["paths"]["site"]) / "readme").write_text("three\n")
        other = c.call("git.commit", dict(ticket=t["id"], attempt=t["attempt"]))
        self.assertNotEqual(first["candidate"], other["id"])
        with mock.object(delivery, "now", return_value=now() + 601):
            second = self.direct_interruption(other["id"])
        slot = c.need("attempt", t["attempt"])
        self.assertEqual(slot["direct_checks"], {p["candidate"]: p["run"] for p in (first, second)})
        prior = c.need("ticket", t["id"])
        c.call("ticket.hold", dict(self.key, expected=prior["rev"], hold=True))
        c.call("recover", {})
        c.call("recover", {})
        for pending in (first, second):
            cid = pending["candidate"]
            self.assertEqual(c.need("proof", cid)["state"], "interrupted")
            self.assertFalse(c.need("verification", pending["run"])["passed"])
            with self.assertRaisesRegex(Error, "stale_attempt"):
                c.call("check.run", dict(candidate=cid))
        self.assertEqual(c.need("ticket", t["id"])["tries"], 1)

    def test_direct_check_cannot_settle_another_run_or_controller(self):
        import work

        c, t = self.c, self.ticket
        pending = self.direct_interruption(self.direct())
        slot = c.need("attempt", t["attempt"])
        current = c.need("ticket", t["id"])
        cid = pending["candidate"]
        for changed in (dict(verifier="another"), dict(run="newer"), dict(candidate="other"),
                        dict(ticket="other"), dict(state="passed", passed=True)):
            with self.subTest(changed=changed):
                proof = c.put("proof", cid, dict(pending, **changed))
                work.interrupt_check(c, current, slot, "revoked")
                self.assertEqual(c.need("proof", cid), proof)
                self.assertFalse(c.get("verification", pending["run"]))
        c.put("proof", cid, pending)
        work.interrupt_check(c, dict(current, attempt=None), dict(slot, state="suspended"), "driver_lost")
        self.assertEqual(c.need("proof", cid)["state"], "running")

    def test_late_direct_check_after_interruption(self):
        from unittest.mock import patch as mock
        from core import Context, Error
        import delivery_scope

        c = self.c
        cid = self.direct()
        prior = c.need("ticket", self.ticket["id"])
        def recover(*args):
            other = Context(c.home, "suspend-direct")
            try:
                other.call("ticket.hold", dict(self.key, expected=prior["rev"], hold=True))
                other.call("recover", {})
                other.unlock()
            finally:
                other.db.close()
                other._writer_lock.close()
        with mock.object(delivery_scope, "execute", side_effect=recover):
            with self.assertRaisesRegex(Error, "superseded"):
                c.call("check.run", dict(candidate=cid))
        proof = c.need("proof", cid)
        self.assertEqual(proof["state"], "interrupted")
        self.assertFalse(c.need("verification", proof["run"])["passed"])

    def test_same_direct_check_superseded_then_selected(self):
        from unittest.mock import patch as mock
        import delivery
        from core import now, Error

        c, t = self.c, self.ticket
        cid = self.direct()
        first = self.direct_interruption(cid)
        with self.assertRaisesRegex(Error, "busy"):
            c.call("check.run", dict(candidate=cid))
        self.assertEqual(c.need("proof", cid), first)
        self.assertIsNone(c.get("verification", first["run"]))
        current = c.need("ticket", t["id"])
        selected = c.put("ticket", t["id"], dict(current, state="verifying", candidate=cid))
        with mock.object(delivery, "now", return_value=now() + 601):
            second = self.direct_interruption(cid)
        retired = c.need("verification", first["run"])
        self.assertEqual((retired["state"], retired["reason"]), ("interrupted", "superseded"))
        self.assertFalse(retired["passed"])
        self.assertNotEqual(second["run"], first["run"])
        self.assertEqual(c.need("proof", cid), second)
        c.call("ticket.hold", dict(self.key, expected=selected["rev"], hold=True))
        c.call("recover", {})
        self.assertEqual(c.need("verification", first["run"]), retired)
        self.assertFalse(c.need("verification", second["run"])["passed"])
        self.assertEqual(c.need("proof", cid)["state"], "interrupted")

    def test_stale_ambiguous_check_is_not_replaced(self):
        from unittest.mock import patch as mock
        import delivery
        from core import now, Error

        c = self.c
        cid = self.direct()
        first = self.direct_interruption(cid)
        for changed in (dict(verifier="other"), dict(candidate="other"), dict(ticket="other"),
                        dict(run="other"), dict(project="other"), dict(run=None)):
            with self.subTest(changed=changed), mock.object(delivery, "now", return_value=now() + 601):
                altered = c.put("proof", cid, dict(first, **changed))
                with self.assertRaisesRegex(Error, "busy"):
                    c.call("check.run", dict(candidate=cid, fresh=True))
                self.assertEqual(c.need("proof", cid), altered)
                self.assertIsNone(c.get("verification", first["run"]))


class QueueReads(unittest.TestCase):
    def setUp(self):
        import sys
        import tempfile
        from pathlib import Path
        from helper import ROOT

        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.pop, 0)
        from core import Context

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        c = self.c = Context(root / "home", "initial", True)
        self.addCleanup(c._writer_lock.close)
        self.addCleanup(c.db.close)
        c.call("project.create", dict(id="docs"))
        for key in ("one", "two", "three", "four"):
            c.call("ticket.submit", dict(id=key, title=key, project="docs", authorized=True,
                   scope=["app/file"], acceptance=["updated"],
                   verification={"updated": dict(path="app/file", equals="new")}))

    def test_queue_preserves_reasons_and_reads_histories_once(self):
        from unittest.mock import patch as mock
        import work

        c = self.c
        c.put("attempt", "past", dict(state="completed"))
        c.put("attempt", "live", dict(state="active", ticket="two", worker="local"))
        c.put("proof", "past", dict(state="passed"))
        stamp = c.put("proof", "inflight", dict(state="running"))["updated"]
        c.put("question", "z", dict(state="pending", tickets=["one", "two"]))
        c.put("question", "a", dict(state="pending", tickets=["one"]))
        for age in (599, 600):
            with mock("work.now", return_value=stamp + age):
                expected = [work.explain(c, t) for t in work.order(c)]
                for operation in ("status", "foreman"):
                    with mock.object(c, "all", wraps=c.all) as reads:
                        queue = c.call(operation, {})["queue"]
                    self.assertEqual(queue, expected)
                    reasons = {r["ticket"]: r["reasons"] for r in queue}
                    self.assertEqual(reasons["one"], ["question:z", "question:a", *reasons["four"]])
                    self.assertEqual(reasons["four"], ["worker_busy", "capacity"] +
                                     (["ci_backpressure"] if age < 600 else []) + ["conflict:two"])
                    for kind in ("proof", "attempt", "question"):
                        self.assertEqual(sum(call.args == (kind,) for call in reads.call_args_list), 1, kind)

    def test_same_transaction_never_reuses_eligibility(self):
        from core import Error

        c = self.c
        self.assertTrue(all(r["eligible"] for r in c.call("status", {})["queue"]))
        c.put("proof", "inflight", dict(state="running"))
        with self.assertRaises(Error) as raised:
            c.call("claim", dict(ticket="one"))
        self.assertEqual(raised.exception.code, "ineligible")
        self.assertTrue(all(r["reasons"] == ["ci_backpressure"] for r in c.call("status", {})["queue"]))
        self.assertEqual(c.all("reservation"), [])
        c.put("proof", "inflight", dict(state="passed"))
        c.put("question", "q", dict(state="pending", tickets=["two"]))
        rows = {r["ticket"]: r for r in c.call("status", {})["queue"]}
        self.assertEqual(rows["two"]["reasons"], ["question:q"])
        self.assertTrue(rows["one"]["eligible"])

    def test_search_rechecks_selected_ticket_before_reservation(self):
        from unittest.mock import patch as mock
        from core import Error
        import work

        c = self.c
        check = work.blockers

        def start_proof_after_search(*args, **kwargs):
            reasons = check(*args, **kwargs)
            if not reasons:
                c.put("proof", "inflight", dict(state="running"))
            return reasons

        with mock.object(work, "blockers", side_effect=start_proof_after_search):
            with self.assertRaises(Error) as raised:
                c.call("claim", {})
        self.assertEqual(raised.exception.code, "ineligible")
        self.assertEqual(c.all("attempt"), [])
        self.assertEqual(c.all("reservation"), [])

    def test_idle_dispatch_scans_proofs_once_and_keeps_friction(self):
        from unittest.mock import patch as mock

        c = self.c
        c.put("system", "instance", dict(c.need("system", "instance"), autonomous=True))
        c.put("proof", "inflight", dict(state="running"))
        with mock("agents.qualified"), mock.object(c, "all", wraps=c.all) as reads:
            self.assertEqual(c.call("tick", {})["state"], "idle")
        self.assertEqual(sum(call.args == ("proof",) for call in reads.call_args_list), 1)
        self.assertEqual(len(c.all("friction")), 4)
        self.assertTrue(all(set(row["open"]) == {"verification"} for row in c.all("friction")))
        self.assertEqual(c.all("attempt"), [])

    def test_legacy_question_still_blocks_whole_ticket_id(self):
        from core import Error

        c = self.c
        c.put("question", "legacy", dict(state="pending", tickets="one"))
        rows = {r["ticket"]: r for r in c.call("status", {})["queue"]}
        self.assertEqual(rows["one"]["reasons"], ["question:legacy"])
        with self.assertRaises(Error) as raised:
            c.call("claim", dict(ticket="one"))
        self.assertEqual(raised.exception.code, "ineligible")
        self.assertEqual(c.all("reservation"), [])

    def test_decision_rejects_non_list_before_binding_any_ticket(self):
        from core import Error

        c = self.c
        for key in "one":
            c.call("ticket.submit", dict(id=key, title=key, project="docs"))
        args = dict(project="docs", scope="app", rule="theme", audience=["owner"], question="Which?",
                    fields=["color"], options=["blue"], recommendation="blue", evidence=["file"])
        for targets in ("one", {"one": True}, ["one", 2]):
            with self.assertRaises(Error) as raised:
                c.call("decision.ask", dict(args, tickets=targets))
            self.assertEqual(raised.exception.code, "invalid_tickets")
            self.assertFalse(c.all("question"))
            self.assertFalse(any(t["rules"] for t in c.all("ticket")))
        answer = c.call("decision.ask", dict(args, tickets=["one"]))
        self.assertEqual(answer["tickets"], ["one"])
