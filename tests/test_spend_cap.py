"""An agent whose runs cost money works only if something ends a run once it has cost what it may."""
import sys
import unittest
from unittest.mock import patch

import test_ticket_agent as shared
from test_control import git
from test_not_sent import NotSent
from test_runtime import IMAGE
from test_ticket_start import agents, core, ticket_start, work

import friction
import ops
import spend_cap

NATIVE = agents.native
PAID = dict(metered=True, enforced_cash=2, hard_cap_reference="the project's own limit", credential="key")


class Cap(shared.Case):
    def setUp(self):
        super().setUp()
        for key in ("factory", "project-docs"):
            self.c.put("allowance", key, dict(limits=dict(cash=9)))

    def contain(self):
        """The command is built for real. What starts is a small program in place of the container."""
        self.enterContext(patch.object(agents, "native", lambda *a: NATIVE(*a) and (
            [sys.executable, "-ISc", shared.AGENT, str(self.started)], None)))
        self.enterContext(patch.object(agents.checks, "private_docker", lambda: ""))

    def stored(self, key="paid", provider="codex", **fields):
        """As a version that did not ask for an end has left it."""
        return self.c.put("profile", key, {**dict(provider=provider, image=IMAGE, authorized=True, enabled=True,
                                                  expires=core.now() + 10**6), **PAID, **fields})

    def begin(self, **fields):
        """The owner lets every ticket start, and one is there."""
        self.set(limits=dict(ticket_cash=5, day_cash=9))
        self.sync()
        return self.complete(**{**dict(budget=dict(cash=2, seconds=900)), **fields})

    def answered(self):
        """The small program does not answer in the words of Codex."""
        return patch.object(agents, "parse", lambda *_: dict(session=None, usage={}, model=None, effort=None, guidance_used=[]))

    def by_itself(self):
        """What the service does in one pass."""
        s = self.c.need("system", "instance")
        self.c.put("system", "instance", dict(s, autonomous=True, paused=False))
        self.sync()
        with patch.object(agents, "qualified"):
            result = self.c.call("dispatch", {})
        self.c.lock()
        return result["state"]

    def refusal(self, key, **fields):
        with self.assertRaises(core.Error) as caught:
            self.agent(key, **fields)
        return caught.exception

    def nothing_happened(self):
        self.assertEqual((self.of("1")["tries"], self.c.all("attempt"), self.c.all("reservation"), self.started.exists()),
                         (0, [], [], False))

    def test_nobody_can_enroll_or_change_an_agent_whose_runs_nothing_ends(self):
        for provider, argv in (("codex", None), ("external", ["true"])):
            with self.subTest(provider):
                e = self.refusal("new", provider=provider, argv=argv, **PAID)
                self.assertEqual((e.code, self.c.get("profile", "new")), ("unbounded_meter", None))
                self.assertIn("Nothing ends a run of " + provider, str(e))
                for way in ("subscription", "leave out metered", "claude with a key", "profile.enable with enabled false"):
                    self.assertIn(way, e.next)
        before = self.stored()
        self.assertEqual(self.refusal("paid", provider="codex", argv=None, **PAID).code, "unbounded_meter")
        self.assertEqual(self.c.need("profile", "paid"), before)
        # Both ways out that it names are open.
        self.assertFalse(self.agent("paid", provider="codex", argv=None, enabled=False, **PAID)["enabled"])
        self.assertEqual(self.agent("paid", provider="codex", argv=None, volume="login")["volume"], "login")

    def test_an_agent_is_turned_off_and_on_with_one_command(self):
        before = self.stored()
        for wrong in (dict(), dict(enabled="no"), dict(enabled=False, model="other"), dict(enabled=False, expected=before["rev"] + 1)):
            with self.subTest(wrong), self.assertRaises(core.Error):
                self.c.call("profile.enable", dict(id="paid", **wrong))
        self.assertEqual(self.c.need("profile", "paid"), before)
        off = self.c.call("profile.enable", dict(id="paid", enabled=False, expected=before["rev"]))
        self.assertEqual({k: v for k, v in off.items() if k not in ("rev", "updated")}, {k: v for k, v in dict(before, enabled=False).items() if k not in ("rev", "updated")})
        self.assertEqual(self.c.call("profile.enable", dict(id="paid", enabled=False))["rev"], off["rev"])  # Once more changes nothing.
        with self.assertRaises(core.Error) as caught:
            self.c.call("profile.enable", dict(id="paid", enabled=True))
        self.assertEqual(caught.exception.code, "unbounded_meter")
        # One that is stopped at its cost comes back as it was. Nobody has to send all of it again.
        self.agent("key", provider="claude", argv=None, **PAID)
        for on in (False, True):
            key = self.c.call("profile.enable", dict(id="key", enabled=on))
            self.assertEqual((key["enabled"], key["enforced_cash"]), (on, 2))
        for changes in (dict(authorized=False), dict(expires=core.now() - 1)):
            self.c.put("profile", "key", dict(key, enabled=False, **changes))
            with self.subTest(changes), self.assertRaises(core.Error) as caught:
                self.c.call("profile.enable", dict(id="key", enabled=True))
            self.assertEqual(caught.exception.code, "unauthorized")

    def moving(self, provider="codex", **fields):
        """This agent finished a change, and something else landed first."""
        self.stored(provider=provider)
        t = self.begin(**fields)
        with self.older(), patch.object(ops, "secret", lambda *_: "-"), self.answered():
            self.assertEqual(self.c.call("run", dict(ticket=t["id"], until="verify"))["state"], "integrating")
        slot, = self.c.all("attempt")
        draft = agents.snapshot(self.c, self.of("1"), slot)
        work.finish(self.c, slot, "ready", "stacked", checkpoint=draft, drafted=draft, spared=work.spare(self.c, self.of("1"), slot["id"]))
        # Nobody knows what the first run cost, so the whole amount counts, and that was all the money of the ticket.
        self.assertEqual(self.c.need("reservation", slot["id"])["debit"]["cash"], 2)
        self.c.commit()
        self.started.unlink()
        return self.of("1")

    def test_a_finished_change_moves_without_an_agent_and_without_money(self):
        for fields in ({}, dict(authorized=True, profile="paid"), dict(provider="claude")):
            with self.subTest(fields):
                home = self.c
                t = self.moving(**fields)
                said = work.explain(self.c, t, True)
                self.assertEqual((said["reasons"], said["next_reason"], said["route"]["profile"]), ([], "finished_draft", "paid"))
                self.assertEqual(self.by_itself(), "worked")
                self.assertEqual((self.of("1")["state"], self.started.exists()), ("completed", False))
                self.assertEqual(sorted(x["debit"]["cash"] for x in self.c.all("reservation")), [0, 2])
                self.assertIs(home, self.c)
                self.tearDown()
                self.doCleanups()
                self.setUp()

    def test_a_finished_change_that_waits_to_be_sent_needs_no_agent_either(self):
        source, self.away = self.c.home / "source", self.c.home.parent / "away.git"
        git(self.c.home, "clone", "-q", "--bare", "--no-local", str(source), str(self.away))
        NotSent.connect(self, "fetch", "publish")
        self.stored()
        t = self.begin()
        with self.older(), patch.object(ops, "secret", lambda *_: "-"), self.answered():
            self.assertEqual(self.by_itself(), "worked")
        self.started.unlink()
        self.assertEqual((self.of("1")["cause"], self.who()), ("not_sent", ["suspended"]))
        sent = NotSent.send(self, "1")
        self.assertEqual((git(self.away, "rev-parse", sent["ref"]), self.started.exists()), (sent["sha"], False))
        self.assertEqual(sent["ticket"], t["id"])

    def test_if_it_needs_an_agent_after_all_it_waits_and_costs_nothing(self):
        t = self.moving()
        self.c.put("ticket", t["id"], dict(t, version=t.get("version", 0) + 1))  # What it asks for has changed.
        self.by_itself()
        t, last = self.of("1"), self.c.all("attempt")[-1]
        self.assertEqual((t["state"], self.who(), self.started.exists()), ("ready", [spend_cap.CAUSE], False))
        self.assertEqual((last["reason"], self.c.need("reservation", last["id"])["debit"]["cash"]), (spend_cap.CAUSE, 0))

    def test_if_it_needs_a_capped_agent_after_all_the_money_is_booked_then(self):
        for cash, state in ((2, ("suspended", "budget_exhausted")), (4, ("completed", "release active"))):
            with self.subTest(cash):
                t = self.moving(provider="claude")
                self.c.put("ticket", t["id"], dict(t, version=t.get("version", 0) + 1, budget=dict(t["budget"], cash=cash)))
                with patch.object(ops, "secret", lambda *_: "-"), self.answered():
                    self.by_itself()
                last = self.c.all("attempt")[-1]
                self.assertEqual(((self.of("1")["state"], self.of("1")["cause"]), self.started.exists()), (state, cash == 4))
                self.assertEqual(self.c.need("reservation", last["id"])["debit"]["cash"], cash - 2)
                self.tearDown()
                self.doCleanups()
                self.setUp()

    def test_taking_a_finished_change_up_by_hand_books_the_money_for_an_agent(self):
        """Whoever claims it gets an agent and no move, so that is no way around the limit."""
        for cash in (2, 4):
            with self.subTest(cash), patch.object(ops, "secret", lambda *_: "-"), self.answered():
                t = self.moving(provider="claude")
                t = self.c.put("ticket", t["id"], dict(t, budget=dict(t["budget"], cash=cash)))
                if cash == 2:
                    with self.assertRaises(core.Error):
                        self.c.call("claim", dict(ticket=t["id"]))
                    self.c.db.rollback()
                    self.c.lock()
                    self.assertEqual((len(self.c.all("reservation")), self.of("1")["drafted"]), (1, t["drafted"]))
                else:
                    slot = self.c.call("claim", dict(ticket=t["id"]))
                    self.assertEqual(self.c.need("reservation", slot["id"])["debit"]["cash"], 2)
                    self.c.call("run", {"ticket": t["id"], "continue": slot["fence"]})
                    self.assertTrue(self.started.exists())
                self.tearDown()
                self.doCleanups()
                self.setUp()

    def test_no_agent_starts_on_money_that_is_not_booked(self):
        """Whatever led to it. The last look is where it starts."""
        t = self.moving(provider="claude")
        t = self.c.put("ticket", t["id"], dict(t, budget=dict(t["budget"], cash=4)))
        slot = self.c.call("claim", dict(ticket=t["id"]))
        booked = self.c.need("reservation", slot["id"])
        less = dict(debit=dict(booked["debit"], cash=1), limits=dict(booked["limits"], cash=1))
        self.c.put("reservation", slot["id"], dict(booked, **less))
        self.c.put("attempt", slot["id"], dict(self.c.need("attempt", slot["id"]), route=dict(slot["route"], **less)))
        with patch.object(ops, "secret", lambda *_: "-"), self.answered(), self.assertRaises(core.Error) as caught:
            self.c.call("run", {"ticket": t["id"], "continue": slot["fence"]})
        self.assertEqual((caught.exception.code, self.of("1")["state"], self.started.exists()), ("budget_exhausted", "suspended", False))

    def test_a_finished_change_goes_to_an_agent_that_could_also_work_on_it(self):
        """The paid one is cheaper on paper, and its money is used up."""
        t = self.moving(provider="claude", authorized=True, profiles=["paid", "writer"])
        self.stored(provider="claude", expected_cost=0, expected_seconds=1)
        self.agent("writer", expected_cost=1, expected_seconds=900)
        route = work.explain(self.c, t, True)["route"]
        self.assertEqual((route["profile"], route["because"]), ("writer", "it could also work on the change if that is needed"))
        self.c.put("ticket", t["id"], dict(t, version=t.get("version", 0) + 1))
        self.by_itself()
        self.assertEqual((self.of("1")["state"], self.c.all("attempt")[-1]["route"]["profile"], self.started.exists()), ("completed", "writer", True))

    def test_booking_itself_refuses_an_agent_without_a_cap(self):
        """The queue leaves such an agent out before. Whoever books without asking there gets the same answer."""
        self.stored()
        t = self.begin(authorized=True, profile="paid")
        with self.assertRaises(core.Error) as caught:
            work.economy.reserve(self.c, t, core.uid())
        self.assertEqual(caught.exception.code, spend_cap.CAUSE)

    def test_a_cost_that_nobody_knows_stays_booked(self):
        self.stored()
        t = self.begin()
        with self.older():
            slot = work.claim(self.c, dict(ticket=t["id"]))
        self.c.put("attempt", slot["id"], dict(slot, launching=True))
        work.set_aside(self.c, self.of("1"), self.c.need("attempt", slot["id"]), spend_cap.CAUSE)
        self.assertEqual(self.c.need("reservation", slot["id"])["debit"]["cash"], 2)

    def test_an_agent_that_costs_money_for_each_run_looks_at_nothing(self):
        """Looks and preparation run by themselves and have no money of their own, even where the cost has an end."""
        key = self.agent("key", provider="claude", argv=None, roles=["foreman"], volume="login")
        allowed = dict(profile="key", revision=key["rev"], until=core.now() + 10**5)
        self.assertTrue(work.standing.granted(self.c, "docs", allowed))
        self.c.put("profile", "key", dict(key, **PAID))
        self.assertFalse(work.standing.granted(self.c, "docs", dict(allowed, revision=key["rev"] + 1)))

    def test_an_agent_that_is_turned_off_is_no_reason(self):
        self.stored()
        self.agent("writer", enabled=False)
        self.begin(authorized=True, profiles=["paid", "writer"])
        said = self.c.call("explain", dict(ticket=self.of("1")["id"]))
        self.assertEqual(said["reasons"], [spend_cap.CAUSE])  # The other one cannot do it.
        self.complete("2", authorized=True, profile="paid")
        self.assertEqual(self.who("2"), [spend_cap.CAUSE])
        self.c.call("profile.enable", dict(id="paid", enabled=False))
        for key in "12":
            self.assertNotIn(spend_cap.CAUSE, self.who(key))
        self.assertNotIn("no_spend_cap", self.c.call("health", {}))

    def test_the_others_are_enrolled_as_before(self):
        self.assertTrue(self.agent("key", provider="claude", argv=None, **PAID)["metered"])
        for missing in PAID.keys() - {"metered"}:
            self.assertEqual(self.refusal("half", provider="claude", argv=None, **{k: v for k, v in PAID.items() if k != missing}).code,
                             "unbounded_meter")
        for provider in ("claude", "codex"):
            self.assertNotIn("metered", self.agent(provider, provider=provider, argv=None, volume="login"))
        self.assertEqual(self.c.call("health", {}).get("no_spend_cap"), None)

    def test_the_program_of_the_agent_gets_the_amount_and_the_command_is_otherwise_the_same(self):
        def command(**fields):
            cmd, _ = NATIVE(self.c, dict(image=IMAGE, model="m", effort="high", **fields), {}, "/seed")
            return cmd[cmd.index(IMAGE) + 1:], [cmd[n + 1] for n, part in enumerate(cmd) if part == "-e"]
        claude = ["claude", "-p", "--output-format", "json", "--permission-mode", "acceptEdits", "--tools", "Read,Write,Edit,Glob,Grep",
                  "--setting-sources", "user", "--effort", "high"]
        codex = ["codex", "exec", "--json", "--skip-git-repo-check", "--sandbox", "workspace-write", "-c", 'model_reasoning_effort="high"']
        home, model = "HOME=/tmp/home", ["--model", "m"]
        self.assertEqual(command(provider="claude", **PAID), ([*claude, "--max-budget-usd", "2", *model], [home, "ANTHROPIC_API_KEY"]))
        self.assertEqual(command(provider="claude", volume="login"), ([*claude, *model], [home]))
        self.assertEqual(command(provider="codex", volume="login"), ([*codex, *model], [home]))
        self.assertEqual(command(provider="external", argv=["agent", "go"]), (["agent", "go"], [home]))
        for provider in ("codex", "external"):
            with self.subTest(provider), self.assertRaises(core.Error) as caught:
                command(provider=provider, argv=["agent"], **PAID)
            self.assertEqual(caught.exception.code, spend_cap.CAUSE)

    def test_a_ticket_waits_says_why_and_goes_on_by_itself(self):
        before = self.stored()
        t = self.begin()
        self.assertEqual([self.by_itself() for _ in range(3)], ["idle"] * 3)
        said = self.c.call("explain", dict(ticket=t["id"]))
        self.assertEqual((said["reasons"], friction.category(said["reasons"][0])), ([spend_cap.CAUSE], "worker"))
        for part in ("profile.put", "subscription", "claude with a key"):
            self.assertIn(part, said["next"])
        self.nothing_happened()
        self.assertEqual(self.c.need("profile", "paid"), before)  # An older version finds it as it left it.
        self.agent("writer")
        self.assertEqual(self.by_itself(), "worked")
        self.assertEqual((self.of("1")["state"], self.of("1")["tries"]), ("completed", 1))
        attempt, = self.c.all("attempt")
        self.assertEqual(attempt["route"]["profile"], "writer")

    def test_a_ticket_that_names_only_this_agent_waits_for_it(self):
        self.stored()
        t = self.begin(authorized=True, profile="paid")
        self.agent("writer")  # Somebody decided who does it, so nobody else takes it.
        self.assertEqual((self.by_itself(), work.explain(self.c, self.of("1"))["reasons"]), ("idle", [spend_cap.CAUSE]))
        self.nothing_happened()
        self.agent("paid", provider="codex", argv=None, volume="login")
        with self.answered():
            self.assertEqual(self.by_itself(), "worked")
        self.assertEqual((self.of("1")["state"], self.c.all("attempt")[0]["route"]["profile"], self.of("1")["id"]), ("completed", "paid", t["id"]))

    def test_of_several_agents_another_one_takes_the_ticket(self):
        self.stored(expected_cost=0, expected_seconds=1)  # It would be the cheapest and the fastest.
        self.begin(authorized=True, profiles=["paid", "writer"])
        self.agent("writer", expected_cost=1, expected_seconds=900)
        booked = self.reserved()
        self.assertEqual((booked["profile"], booked["alternatives"]["paid"]["excluded"]), ("writer", [spend_cap.CAUSE]))
        # While that one rests, the ticket waits for it and says until when.
        p, until = self.c.need("profile", "writer"), core.now() + 500
        self.c.put("agent_limit", "writer", dict(revision=p["rev"], since=core.now(), times=0, until=until))
        said = work.explain(self.c, self.of("1"), True)
        self.assertEqual((said["reasons"], said["waits_until"]), (["agent_limit"], until))
        self.c.delete("agent_limit", "writer")
        # When the other one cannot work, it would take this one and nothing else to go on.
        self.agent("writer", enabled=False)
        said = work.explain(self.c, self.of("1"), True)
        self.assertEqual(said["reasons"], [spend_cap.CAUSE])
        self.assertIn("subscription", said["next"])
        self.stored(projects=["shop"])
        self.assertEqual(work.explain(self.c, self.of("1"), True)["reasons"], ["no_eligible_profile"])
        self.nothing_happened()

    def test_a_ticket_that_lacks_more_than_that_says_so(self):
        self.stored()
        self.begin(budget=dict(cash=1, seconds=900))
        self.assertEqual(self.who(), ["no_agent"])  # It could not pay for this agent either.
        p = self.c.need("project", "docs")
        self.c.call("project.policy", dict(project="docs", expected=p["rev"], policy=dict(p["policy"], profiles=["writer"])))
        self.complete("2", authorized=True, profile="paid")
        self.assertEqual(self.who("2"), [spend_cap.CAUSE, "profile_denied"])

    def test_a_paid_agent_that_is_stopped_works_as_before(self):
        self.stored()
        self.agent("key", provider="claude", argv=None, **PAID)
        self.begin()
        self.assertEqual(self.who(), ["key"])
        self.assertEqual(self.reserved()["debit"]["cash"], 2)

    def test_a_worker_on_another_machine_may_take_it(self):
        self.stored()
        t = self.begin()
        shared.Agents.far(self)
        self.assertEqual((self.who(), work.blockers(self.c, t, worker="far")), ([spend_cap.CAUSE], []))
        self.assertTrue(ticket_start.portable(self.c, self.c.need("project", "docs"), t))

    def older(self):
        """A version that did not ask."""
        return patch.multiple(spend_cap, enforced=lambda p: True, arguments=lambda p: [])

    def test_work_that_an_older_version_took_up_but_never_began_costs_no_try_and_no_money(self):
        self.stored()
        t = self.begin()
        with self.older():
            slot = work.claim(self.c, dict(ticket=t["id"]))
        self.assertEqual(self.c.need("reservation", slot["id"])["debit"]["cash"], 2)
        with self.assertRaises(core.Error) as caught:
            self.c.call("run", {"ticket": t["id"], "continue": slot["fence"]})
        self.c.lock()
        t = self.of("1")
        self.assertEqual((caught.exception.code, t["state"], work.counted(t), self.started.exists()), (spend_cap.CAUSE, "ready", 0, False))
        self.assertEqual(self.c.need("reservation", slot["id"])["debit"]["cash"], 0)
        self.assertEqual(self.who(), [spend_cap.CAUSE])

    def test_work_that_had_begun_is_finished(self):
        self.stored()
        t = self.begin()
        with self.older(), patch.object(ops, "secret", lambda *_: "-"), self.answered():
            self.assertEqual(self.c.call("run", dict(ticket=t["id"], until="commit"))["state"], "verifying")
        slot, = self.c.all("attempt")
        self.assertEqual(slot["route"]["profile"], "paid")
        self.c.call("run", {"ticket": t["id"], "continue": slot["fence"]})
        self.assertEqual((self.of("1")["state"], len(self.c.all("attempt"))), ("completed", 1))

    def test_health_names_it_and_is_well(self):
        self.agent("key", provider="claude", argv=None, **PAID)
        before = self.c.call("health", {})["alerts"]
        self.stored()
        report = self.c.call("health", {})
        row, = report["no_spend_cap"]
        self.assertEqual((row["agent"], row["provider"]), ("paid", "codex"))
        self.assertIn("millwright profile enable --id paid --enabled false", row["next"])
        self.assertEqual(report["alerts"], before)  # An alert would hold up updates of the whole factory.
        self.agent("paid", provider="codex", argv=None, enabled=False, **PAID)
        self.assertNotIn("no_spend_cap", self.c.call("health", {}))

    def test_the_setting_for_tickets_names_it_where_it_matters(self):
        self.stored(projects=["docs"])
        self.assertEqual([row["agent"] for row in self.c.call("start.show", dict(project="docs"))["no_spend_cap"]], ["paid"])
        plan = self.set()
        shown = self.c.call("start.show", dict(project="docs"))
        for answer in (plan, shown):
            self.assertEqual((answer["agents"], [row["agent"] for row in answer["no_spend_cap"]]), ([], ["paid"]))
        self.assertIn(spend_cap.CAUSE, shown["meaning"])
        self.assertEqual(spend_cap.told(self.c, "shop"), {})
        # It is information. What the owner approved does not depend on it.
        a = dict(project="docs", tickets="everything", expected=self.c.need("ticket_start", "docs")["rev"])
        approval = self.c.call("start.set", a)["approve"]
        self.agent("paid", provider="codex", argv=None, enabled=False, **PAID)
        again = self.c.call("start.set", a)
        self.assertEqual((again["approve"], again.get("no_spend_cap")), (approval, None))


def load_tests(*_):
    return unittest.TestSuite(Cap(name) for name in vars(Cap) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
