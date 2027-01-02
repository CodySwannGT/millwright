"""An error is reported from outside, and gets fixed with nobody touching it. From the signed report to the finished change."""
import hmac
import sys
import unittest
from unittest.mock import patch

import test_ticket_agent as shared
from test_ticket_agent import agents, core, ticket_start, work

sys.path.insert(0, str(shared.Path(__file__).resolve().parents[1] / "engine"))
try:
    import ticket_prepare
finally:
    sys.path.pop(0)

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

    def why(self, key):
        return work.blockers(self.c, self.of(key))

    def wanted(self, *keys):
        """Tickets that the team wrote, each ready to start."""
        for key in keys:
            self.complete(key, scope=[f"site/page-{key}.html"], verification={"The page shows Saturday": dict(
                path=f"site/page-{key}.html", contains="Saturday 9-13")})

    def begin(self, key):
        self.assertEqual(self.why(key), [])
        attempt = self.c.call("claim", dict(ticket=self.of(key)["id"]))
        self.offset += 5
        work.finish(self.c, self.c.need("attempt", attempt["id"]), "superseded", "done")

    def test_a_day_full_of_other_work_still_has_room_for_an_error(self):
        full = ["authorization", "start_day"]
        self.assertIn("A fifth of that is kept for errors", self.set(limits=dict(day_tickets=3))["effect"])
        self.wanted("1", "2", "3")
        self.begin("1")
        self.begin("2")
        self.assertEqual(self.why("3"), full)
        error, other = self.report(), self.report(data=dict(issue=dict(id="888")))
        self.assertEqual(self.waits(error), [])
        self.assertEqual(self.c.need("attempt", self.finish(error)["last_attempt"])["start"]["origin"], "alert")
        # What the owner allowed for the day holds for errors as well.
        self.assertEqual((self.why("3"), self.waits(other)), (full, full))
        self.offset += 90000
        self.sync()
        self.assertEqual((self.why("3"), self.waits(other)), ([], []))
        # An error has had its part of this day. The rest is for everybody.
        self.finish(other)
        self.begin("3")
        self.wanted("4")
        self.begin("4")

    def test_an_error_is_got_ready_when_there_is_no_time_left_for_other_tickets(self):
        """An error that nobody has explained to the factory has to be read by an agent first, like any other ticket."""
        self.agent("reader", roles=["foreman"], projects=["docs"])
        self.set(limits=dict(ticket_seconds=900, day_seconds=3600),
                 agent=dict(profile="reader", revision=self.c.need("profile", "reader")["rev"], until=core.now() + 10**5, seconds=600))
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True, paused=False))
        self.issue("1", title="Saturday hours", body="Saturday is missing")
        self.sync()

        def read(seconds):
            with patch.object(ticket_start.Usage, "of", return_value=dict(tickets={"another"}, seconds=seconds, cash=0)):
                ticket_prepare.schedule(self.c)
            return {t["consultation"]["prepares"] for t in self.c.all("ticket") if t["source"] == "ticket.prepare"}

        self.assertEqual(read(1801), set())
        error = self.report(metric="never-seen")["ticket"]
        self.assertEqual(read(2701), set(), "What the owner allowed for the day holds for errors as well.")
        self.assertEqual(read(1801), {error})

    def test_an_agent_that_takes_long_to_read_leaves_the_time_for_errors(self):
        """The ticket itself would still fit into the day. The agent that gets it ready needs more than that."""
        self.agent("reader", roles=["foreman"], projects=["docs"])
        self.set(limits=dict(ticket_seconds=900, day_seconds=7200),
                 agent=dict(profile="reader", revision=self.c.need("profile", "reader")["rev"], until=core.now() + 10**5, seconds=1800))
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True, paused=False))
        self.issue("1", title="Saturday hours", body="Saturday is missing")
        self.sync()

        def read(seconds):
            with patch.object(ticket_start.Usage, "of", return_value=dict(tickets={"another"}, seconds=seconds, cash=0)):
                ticket_prepare.schedule(self.c)
            return {t["consultation"]["prepares"] for t in self.c.all("ticket") if t["source"] == "ticket.prepare"}

        self.assertEqual(read(3961), set())
        error = self.report(metric="never-seen")["ticket"]
        # Not every alert is an incident. This one comes after the other ticket, and still gets its turn.
        self.c.put("ticket", error, dict(self.c.need("ticket", error), kind="triage", priority=self.of("1")["priority"] - 1))
        self.assertEqual([t["id"] for t in work.order(self.c) if t["id"] in (error, self.of("1")["id"])], [self.of("1")["id"], error])
        self.assertEqual(read(3961), {error})
        self.c.put("ticket", error, dict(self.c.need("ticket", error), state="cancelled"))
        for t in self.c.all("ticket"):
            if t["source"] == "ticket.prepare":
                self.c.put("ticket", t["id"], dict(t, state="cancelled"))
        self.assertEqual(read(3960), {error, self.of("1")["id"]})

    def test_only_an_alert_makes_an_error(self):
        """Anybody who submits a ticket can call it an incident, and agents open tickets, too. Neither has a part of its own."""
        full = ["authorization", "start_day"]
        self.set(limits=dict(day_tickets=3))
        self.wanted("1", "2", "3")
        self.c.put("ticket", self.of("3")["id"], dict(self.of("3"), kind="incident"))
        self.begin("1")
        self.begin("2")
        self.assertEqual(self.why("3"), full)
        error = self.report()
        self.c.put("ticket", error["ticket"], dict(self.one(error), kind="triage"))
        self.assertEqual(self.waits(error), [])
        # One of the two was opened by an agent. That does not use up the part for errors.
        row = next(a for a in self.c.all("attempt") if a["ticket"] == self.of("2")["id"])
        self.c.put("attempt", row["id"], dict(row, start=dict(row["start"], origin="agent")))
        self.assertEqual(self.why("3"), full)

    def test_a_place_can_be_kept_free_for_an_error_which_goes_first(self):
        self.wanted("1", "2")
        self.c.call("claim", dict(ticket=self.of("1")["id"]))
        system = self.c.need("system", "instance")
        self.c.call("configure", dict(expected=system["rev"], slots=2, incident_reserve=1))
        error = self.report()
        self.assertEqual((self.why("2"), self.waits(error)), (["capacity"], []))
        self.assertEqual(work.order(self.c)[0]["id"], error["ticket"])

    def test_the_time_and_money_of_an_error_count_as_its_part_of_the_day(self):
        """An error has worked for 600 seconds and cost 2. So 300 of the 900 seconds are still kept, and no more of the money."""
        limits = dict(day_tickets=20, day_seconds=4500, day_cash=10)
        self.set(limits=limits)
        error = self.report()
        self.assertEqual(self.waits(error), [])
        slot = self.c.call("claim", dict(ticket=error["ticket"]))
        self.offset += 600
        work.finish(self.c, self.c.need("attempt", slot["id"]), "superseded", "done")
        self.wanted("1", "2")
        self.begin("1")
        money = self.c.need("reservation", slot["id"])
        self.c.put("reservation", slot["id"], dict(money, debit=dict(money.get("debit", {}), cash=2)))
        usage = ticket_start.Usage(self.c)
        self.assertEqual([usage.full(self.of("2"), limits, seconds, cash) for seconds, cash in (
            (3300, 0), (3800, 0), (900, 7.5), (900, 8.5))], [False, True, False, True])

    def test_an_error_that_is_worked_on_right_now_uses_its_part(self):
        limits = dict(day_tickets=20, day_seconds=4500, day_cash=0)
        self.set(limits=limits)
        error = self.report()
        self.assertEqual(self.waits(error), [])
        self.c.call("claim", dict(ticket=error["ticket"]))
        self.wanted("1", "2")
        self.begin("1")
        usage = ticket_start.Usage(self.c)
        used, errors = usage.of("docs")["seconds"], usage.errors["docs"]
        self.assertEqual((errors["seconds"], len(errors["tickets"])), (900, 1), "All the time it may take counts.")
        self.assertEqual([usage.full(self.of("2"), limits, 4500 - used + more, 0) for more in (0, 1)], [False, True])

    def test_what_is_kept_of_a_day(self):
        nothing = dict(tickets=0, seconds=0, cash=0)
        large = dict(day_tickets=20, day_seconds=28800, day_cash=10)
        error, other = self.one(self.report()), dict(self.wanted("1") or self.of("1"))

        def full(ticket, limits, used, errors=nothing, seconds=900, cash=0, again=False, starts=True):
            usage = ticket_start.Usage(self.c)
            names = [f"error-{n}" for n in range(errors["tickets"])]
            others = [*([ticket["id"]] if again else []), *(f"other-{n}" for n in range(used["tickets"]))][:used["tickets"] - len(names)]
            usage.projects = {"docs": dict(used, tickets={*names, *others})}
            usage.errors = {"docs": dict(errors, tickets=set(names))}
            return usage.full(ticket, limits, seconds, cash, starts)

        for what, limits, used, more, stops in (
                ("sixteen of twenty tickets are for everybody", large, dict(tickets=15), {}, False),
                ("four are kept", large, dict(tickets=16), {}, True),
                ("one of them is used", large, dict(tickets=16), dict(errors=dict(nothing, tickets=1)), False),
                ("more than four are used", large, dict(tickets=19), dict(errors=dict(nothing, tickets=6)), False),
                ("a ticket that began today is no further one", large, dict(tickets=16), dict(again=True), False),
                ("a fifth of the time", large, dict(tickets=1, seconds=22140), {}, False),
                ("no second more", large, dict(tickets=1, seconds=22141), {}, True),
                ("errors worked already", large, dict(tickets=1, seconds=22141), dict(errors=dict(nothing, seconds=1)), False),
                ("a fifth of the money", large, dict(tickets=1, cash=7), dict(cash=1), False),
                ("no more of it", large, dict(tickets=1, cash=7.5), dict(cash=1), True),
                ("errors cost something already", large, dict(tickets=1, cash=7.5), dict(cash=1, errors=dict(nothing, cash=0.5)), False),
                ("what costs nothing takes none of it", large, dict(tickets=1, cash=9), {}, False),
                ("in a short day there is time for one error", dict(large, day_seconds=3600), dict(tickets=1, seconds=1801), {}, True),
                ("and for others until then", dict(large, day_seconds=3600), dict(tickets=1, seconds=1800), {}, False),
                ("one of two tickets", dict(large, day_tickets=2), dict(tickets=1), {}, True),
                ("the first one always starts", dict(large, day_tickets=1), {}, {}, False),
                ("also when it needs the whole day", dict(large, day_seconds=900), {}, {}, False),
                ("also after an error", dict(large, day_seconds=3600), dict(tickets=1, seconds=100),
                 dict(errors=dict(nothing, tickets=1, seconds=100), seconds=3400), False),
                ("also when it goes on", dict(large, day_seconds=1200), dict(tickets=1, seconds=300), dict(again=True), False)):
            with self.subTest(what):
                used = dict(nothing, **used)
                self.assertEqual(full(other, limits, used, **more), stops)
                self.assertFalse(full(error, limits, used, **{k: v for k, v in more.items() if k != "again"}))
        # However much errors have used, nothing goes beyond what the owner allowed for the day.
        for used, errors, more in ((dict(tickets=20), dict(tickets=6), {}), (dict(tickets=8, seconds=28000), dict(tickets=7, seconds=9000), {}),
                                   (dict(tickets=8, cash=10), dict(tickets=7, cash=5), dict(cash=1))):
            for ticket in (other, error):
                self.assertTrue(full(ticket, large, dict(nothing, **used), dict(nothing, **errors), **more), (used, ticket["id"]))
        # The owner has lowered the limit since. What began today stops as well, as before. A look at it only takes time.
        lowered = dict(large, day_tickets=2)
        for ticket in (other, error):
            self.assertTrue(full(ticket, lowered, dict(nothing, tickets=3), again=True))
            self.assertTrue(full(ticket, large, dict(nothing, tickets=3, cash=11), again=True))
            for limits, used in ((lowered, dict(tickets=3)), (large, dict(tickets=3, cash=11)), (lowered, dict(tickets=3, cash=11))):
                self.assertFalse(full(ticket, limits, dict(nothing, **used), again=True, starts=False))
            self.assertTrue(full(ticket, large, dict(nothing, tickets=3, seconds=28000), again=True, starts=False))
        # Nobody can report an error here any more, so nothing is kept.
        route = self.c.need("route", "errors")
        self.c.call("integrations.remove", dict(id="errors", expected=route["rev"]))
        self.assertFalse(full(other, large, dict(nothing, tickets=19)))
        self.assertNotIn("is kept", self.set()["effect"])


def load_tests(*_):
    return unittest.TestSuite(Alone(name) for name in vars(Alone) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
