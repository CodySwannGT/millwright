"""An error is reported from outside, and gets fixed with nobody touching it. From the signed report to the finished change."""
import hmac
import unittest
from unittest.mock import patch

import test_ticket_agent as shared
from test_ticket_agent import agents, core, ticket_start, work

CLAIM, OTHER = "People see when we are open on Saturday", "People can call us"
KEY = "s" * 40


class Reports(shared.Case):
    """A project that says what its alert means, and an agent that can do it."""

    def setUp(self):
        super().setUp()
        check = dict(cwd="site", cases=["open on Saturday"], compare_paths=["site/hours.html"], argv=[
            "python3", "-ISc", "page = open('hours.html').read()\nreport_case('open on Saturday', 'Saturday' in page)"])
        self.c.call("project.policy", dict(project="docs", expected=self.c.need("project", "docs")["rev"], policy=dict(
            static_only=True, checks=[dict(check, id="saturday"), dict(check, id="phone")],
            review=dict(bindings={CLAIM: ["saturday"], OTHER: ["phone"]}, signals=[
                dict(match=dict(route="errors", service="guide", metric=metric), outcome=claim)
                for metric, claim in (("hours", CLAIM), ("phone", OTHER))]))))
        key = self.c.home / "signing"
        key.write_text(KEY)
        key.chmod(0o600)
        self.c.call("credential.grant", dict(ref="errors-key", file=str(key), project="docs", action="intake:errors",
                                             actors=["owner"], expires=core.now() + 10**7))
        self.c.call("integrations.configure", dict(project="docs", id="errors", provider="sentry", origin="https://example.invalid",
                                                   consent=True, signing="errors-key", target="group", actions=["intake"]))
        self.agent(argv=["python3", "-ISc", shared.AGENT], expires=core.now() + 10**7)
        self.sent = 0

    def report(self, action="created", **fields):
        """One more report of the same error, as the tool that watches the product sends it."""
        self.offset += 5
        self.sent += 1
        e = dict(instance=self.c.instance, project="docs", route="errors", id=f"report-{self.sent}", at=core.now(), payload=dict(dict(
            data=dict(issue=dict(id="777")), action=action, service="guide", metric="hours", trace=f"trace-{self.sent}"), **fields))
        return self.c.call("signals.accept", dict(route="errors", envelope=e, signature=hmac.digest(
            KEY.encode(), core.canonical(e).encode(), "sha256").hex()))

    def one(self, signal):
        return self.c.need("ticket", signal["ticket"])

    def tickets(self):
        return [t["id"] for t in self.c.all("ticket") if t.get("episode")]


class Alone(Reports):
    def setUp(self):
        super().setUp()
        self.set()
        self.sync()

    def waits(self, signal):
        ticket_start.fill(self.c)
        return work.blockers(self.c, self.one(signal))

    def finish(self, signal):
        """The agent does it. The checks need a container, and the last test of `test_ticket_container` has them."""
        done = self.c.call("run", dict(ticket=signal["ticket"], until="commit"))
        self.assertEqual(done["state"], "verifying", done)
        self.c.put("attempt", done["attempt"], dict(self.c.need("attempt", done["attempt"]), state="completed", ended=core.now()))
        return self.c.put("ticket", done["id"], dict(done, state="completed", attempt=None, last_attempt=done["attempt"]))

    def test_fifty_reports_are_one_ticket_and_it_is_worked_on(self):
        signals = [self.report() for _ in range(50)]
        self.assertEqual(self.tickets(), [signals[0]["ticket"]])
        self.assertEqual({s["ticket"] for s in signals}, set(self.tickets()))
        self.assertEqual(self.waits(signals[0]), [])
        t = self.one(signals[0])
        self.assertEqual((t["value"], t["scope"], t["acceptance"], t["authorized"]), (CLAIM, ["site/hours.html"], [CLAIM], False))
        self.finish(signals[0])
        self.assertEqual(self.started.read_text(), t["title"])

    def test_reports_that_mean_different_things_need_somebody_however_many_follow(self):
        first = self.report(metric="phone")
        for _ in range(20):
            self.report()
        self.assertEqual(self.tickets(), [first["ticket"]])
        self.assertEqual(self.waits(first), ["missing_scope", "missing_acceptance", "missing_value"])

    def test_what_an_older_version_counted_on_is_not_guessed(self):
        few = self.report()
        episode = lambda: self.c.need("episode", few["episode"])
        old = lambda: self.c.put("episode", few["episode"], {k: v for k, v in episode().items() if k != "kinds"})
        for _ in range(6):
            self.report()
        old()
        self.report()  # All eight are still at hand, so nothing is missing.
        self.assertEqual(episode()["kinds"], dict(count=8, of=[dict(metric="hours", route="errors", service="guide")]))
        self.report()
        self.assertEqual(episode()["kinds"]["count"], 9)
        # The older version counts one more, and does not say what it was.
        self.c.put("episode", few["episode"], dict(episode(), count=10))
        self.assertEqual(self.waits(few), ["missing_scope", "missing_acceptance", "missing_value"])
        self.report()
        self.assertNotIn("kinds", episode())
        self.assertEqual(self.waits(few), ["missing_scope", "missing_acceptance", "missing_value"])

    def test_the_kinds_it_keeps_have_an_end(self):
        first = self.report()
        for n in range(15):
            self.report(metric=f"other-{n}")
        self.assertEqual(len(self.c.need("episode", first["episode"])["kinds"]["of"]), 16)
        self.assertEqual(self.waits(first), [])
        second = self.report(data=dict(issue=dict(id="778")))
        for n in range(16):
            self.report(metric=f"other-{n}", data=dict(issue=dict(id="778")))
        self.assertNotIn("kinds", self.c.need("episode", second["episode"]))
        self.assertEqual(self.waits(second), ["missing_scope", "missing_acceptance", "missing_value"])

    def test_an_alert_that_stops_and_returns_changes_nothing_about_its_ticket(self):
        signal = self.report()
        self.report("resolved")
        self.assertEqual(self.waits(signal), [])  # It stopped before anybody had looked.
        before = self.one(signal)
        for action in ("created", "resolved", "created"):
            self.report(action)
        self.assertEqual(self.one(signal)["rev"], before["rev"])
        native = agents.native

        def meanwhile(*a):
            held = self.c.db.in_transaction
            if not held:
                self.c.lock()
            self.report("resolved")
            self.c.commit() if held else self.c.unlock()
            return native(*a)
        with patch.object(agents, "native", meanwhile):
            self.finish(signal)
        self.assertTrue(self.c.need("episode", signal["episode"])["recovered"])
        self.assertEqual((self.one(signal)["state"], self.one(signal)["tries"]), ("completed", 1))

    def test_where_the_owner_approves_each_ticket_it_still_needs_another_look(self):
        for n, (setting, own) in enumerate((
                (dict(tickets="ask"), {}), (dict(tickets="chosen", ready=["Ready"]), {}), ({}, dict(own_approval=True)))):
            with self.subTest(setting, **own):
                self.set(**setting)
                about = dict(data=dict(issue=dict(id=f"ask-{n}")))
                signal = self.report(**about)
                self.c.put("ticket", signal["ticket"], dict(self.one(signal), authorized=True, **own))
                # Somebody looks at it again. Nothing is suggested for an alert that is over.
                for action, suggested in (("resolved", {}), ("created", dict(scope=["site/hours.html"]))):
                    self.report(action, **about)
                    t = self.one(signal)
                    self.assertEqual((t["authorized"], t["source_changed"]), (False, True))
                    self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(acceptance=[CLAIM])))
                    self.assertEqual(self.c.call("ticket.refine", dict(ticket=t["id"]))["investigation"]["proposal"], suggested)

    def test_a_ticket_that_waits_since_its_alert_stopped_goes_on_with_the_standing_yes(self):
        self.set("ask")
        new, known, theirs = (self.report(data=dict(issue=dict(id=n))) for n in ("new", "known", "theirs"))
        t = self.one(known)
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
            value=CLAIM, scope=["site/hours.html"], acceptance=[CLAIM])))
        for n in ("new", "known", "theirs"):
            self.report("resolved", data=dict(issue=dict(id=n)))
        # Somebody changed the words of this one in the team's tracker. That is for a person to settle.
        self.c.put("ticket", theirs["ticket"], dict(self.one(theirs), external="tracker/9"))
        self.assertEqual([self.waits(s)[-1] for s in (new, known, theirs)], ["source_changed"] * 3)
        self.set(waiting="include")
        self.sync()
        self.assertEqual([self.waits(s)[-1:] for s in (new, known, theirs)], [[], [], ["source_changed"]])
        # What is over stays as it is, and so does what a process works on.
        for state, attempt in (("completed", None), ("working", "somebody")):
            before = self.c.put("ticket", known["ticket"], dict(self.one(known), state=state, attempt=attempt, source_changed=True))
            ticket_start.fill(self.c)
            self.assertEqual(self.one(known), before)

    def test_an_error_that_is_back_a_day_after_its_fix_gets_another_ticket(self):
        first = self.report()
        self.assertEqual(self.waits(first), [])
        fixed = self.finish(first)
        # The fix has to reach the place first. Until then the same reports go on.
        self.offset += 86000
        self.assertEqual(self.report()["ticket"], fixed["id"])
        self.assertEqual(len(self.tickets()), 1)
        self.offset += 400
        self.report("resolved")
        self.assertEqual(len(self.tickets()), 1)
        back = self.report()
        t = self.one(back)
        self.assertNotEqual(t["id"], fixed["id"])
        self.assertEqual((t["noticed_in"], t["depth"], t["episode"], t["kind"]), (fixed["id"], 1, fixed["episode"], "incident"))
        self.assertIn(f"{fixed['id']} was to fix this, and it is still reported.", t["instructions"])
        self.assertEqual([self.report()["ticket"] for _ in range(12)], [t["id"]] * 12)
        self.sync()
        self.assertEqual(self.waits(back), [])
        # Three times by itself. After that the owner is asked.
        for depth in (2, 3, 4):
            self.finish(back)
            self.offset += 86400
            back = self.report()
            self.sync()
            self.assertEqual(self.one(back)["depth"], depth)
            self.assertEqual(self.waits(back)[:2], ["authorization", "start_chain"] if depth == 4 else [])
        self.assertEqual(len(self.tickets()), 5)

    def test_the_day_counts_from_the_end_of_the_fix(self):
        first = self.report()
        self.assertEqual(self.waits(first), [])
        fixed = self.finish(first)
        self.offset += 86400
        # Somebody adds a note to the finished ticket. The fix is as old as before.
        self.assertGreater(self.c.put("ticket", fixed["id"], dict(fixed, note="seen"))["updated"], fixed["updated"])
        self.assertNotEqual(self.report()["ticket"], fixed["id"])

    def test_what_gets_no_other_ticket(self):
        for n, (fields, change) in enumerate((
                (dict(release="v1"), {}),                       # The old version goes on reporting. The next one has an alert of its own.
                ({}, dict(state="cancelled")), ({}, dict(state="rejected")),  # Somebody said no.
                ({}, dict(state="observing")),                  # It is still on its way.
                ({}, dict(depth=6)))):
            with self.subTest(fields=fields, **change):
                fields = dict(fields, data=dict(issue=dict(id=f"no-{n}")))
                signal = self.report(**fields)
                self.assertEqual(self.waits(signal), [])
                self.c.put("ticket", signal["ticket"], dict(self.finish(signal), **change))
                self.offset += 90000
                self.assertEqual(self.report(**fields)["ticket"], signal["ticket"])
                self.sync()


def load_tests(*_):
    return unittest.TestSuite(Alone(name) for name in vars(Alone) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
