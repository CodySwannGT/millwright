"""An agent fills in what a ticket leaves out, overwrites nobody and asks only for the rest."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from test_control import repo
from test_runtime import IMAGE
import test_ticket_start as shared
from test_ticket_start import core, signals, ticket_start, work

import sys
sys.path.insert(0, str(shared.ROOT / "engine"))
import agents
import ticket_prepare

BODY = "Saturday is missing on the hours page. We open 9 to 13."
DONE = "The hours page shows Saturday"
FILL = dict(value="Customers see the Saturday hours", scope=["site/hours.html"], acceptance=[DONE],
            verification={DONE: dict(path="site/hours.html", contains="Saturday 9-13")}, instructions="Add one row.")


class Case(shared.Tracker):
    policy = dict(static_only=True)

    def source(self, root):
        repo(root, {"hours.html": "Friday 9-17\n", "about.html": "About us\n"})

    def setUp(self):
        super().setUp()
        root = self.c.home / "source"
        self.source(root)
        self.c.call("project.adopt", dict(id="shop2", branch="main", repos={"site": str(root)}, policy=self.policy))
        self.c.call("profile.put", dict(id="reader", provider="external", roles=["foreman"], projects=["shop2"], image=IMAGE,
                                        authorized=True, argv=["true"], expires=core.now() + 10**6))
        s = self.c.need("system", "instance")
        self.c.put("system", "instance", dict(s, autonomous=True, paused=False))
        self.packets, self.answers, self.meanwhile = [], [], None
        self.enterContext(patch.object(agents, "launch", self.launch))
        self.turn_on()
        self.connect("github")
        self.comments = []
        self.sync()

    def connect(self, provider):
        self.provider = provider
        self.c.call("integrations.configure", dict(
            project="shop2", id="tracker", provider=provider, origin="https://example.invalid", consent=True, hosted=True,
            target="team/project" if provider == "github" else "team", actions=["sync"]))

    def turn_on(self, tickets="everything", **fields):
        a = dict(project="shop2", tickets=tickets, expected=self.c.get("ticket_start", "shop2", {}).get("rev", 0), **{
            "agent": dict(profile="reader", revision=1, until=core.now() + 10**5, seconds=600), **fields})
        plan = self.c.call("start.set", a)
        self.c.call("start.set", dict(a, approve=plan["approve"]))
        self.offset += 5
        return plan

    def reply(self, c, r, path, body=None, *_):
        if path.endswith("/comments?per_page=100"):
            return self.comments
        if "/issues/" in path:
            v = self.rows[path.rsplit("/", 1)[1]]
            return dict(title=v["title"], body=v["body"])
        return super().reply(c, r, path, body)

    def launch(self, c, t, workspace, slot):
        root = Path(workspace["paths"]["prepare"])
        self.packets.append(dict(json.loads((root / "ticket.json").read_text()), guide=(root / "README.md").read_text(),
                                 source=sorted(p.relative_to(root).as_posix() for p in (root / "source").rglob("*") if p.is_file())))
        answer = self.answers.pop(0) if self.answers else dict(fill=FILL)
        if self.meanwhile:
            self.meanwhile()
        (root / "report.json").write_text(answer if isinstance(answer, str) else
                                          json.dumps(dict(dict(ticket=self.packets[-1]["ticket"]), **answer)))

    def jobs(self):
        return [t for t in self.c.all("ticket") if t.get("kind") == "prepare" and t["state"] in work.CLAIMABLE]

    def turn(self):
        """One pass: plan, then run what was planned."""
        self.offset += 5
        ticket_prepare.schedule(self.c)
        with patch.object(signals, "http", side_effect=self.reply):
            for t in self.jobs():
                try:
                    self.c.call("run", dict(ticket=t["id"]))
                except core.Error as e:
                    self.c.lock()
                    self.error = e.code
        ticket_prepare.schedule(self.c)
        return len(self.packets)

    def insist(self, answer, key="1"):
        """The agent hears what was wrong with its report, and writes the same again."""
        self.answers = [answer, answer]
        self.turn()
        self.assertEqual((self.row(key)["state"], self.answers), ("queued", [answer]))
        self.turn()

    def new(self, key="1", **fields):
        self.issue(key, **{"title": "Saturday hours", "body": BODY, **fields})
        self.sync()

    def row(self, key="1"):
        return self.c.get("ticket_fill", self.of(key)["id"], {})

    def gaps(self, key="1"):
        return work.blockers(self.c, self.of(key), False)


class Prepare(Case):
    def test_a_title_and_a_few_words_become_a_ticket_that_can_start(self):
        self.comments = [dict(created_at="2026-01-01T00:00:00Z", body="On Sunday we stay closed", author_association="NONE")]
        self.answers = [dict(fill=FILL, assumptions=["Sunday stays as it is"])]
        self.new()
        self.assertIn("missing_scope", self.gaps())
        self.assertEqual(self.turn(), 1)
        t, packet = self.of("1"), self.packets[0]
        self.assertEqual(self.gaps(), [])
        self.assertEqual({k: t[k] for k in FILL}, FILL)
        self.assertFalse(t["authorized"])
        self.assertEqual((packet["text"], packet["comments"][0]["outside"]), (BODY, True))
        self.assertEqual(packet["source"], ["source/site/about.html", "source/site/hours.html"])
        self.assertEqual(self.row()["state"], "filled")
        import knowledge
        self.assertEqual(knowledge.brief(self.c, t, "implementation")["filled_in_by_agent"]["assumptions"], ["Sunday stays as it is"])
        self.assertEqual(self.turn(), 1)

    def test_a_fault_in_one_project_stops_no_other_and_is_shown(self):
        root = self.c.home / "another"
        self.source(root)
        self.c.call("project.adopt", dict(id="first", branch="main", repos={"site": str(root)}, policy=self.policy))
        a = dict(project="first", tickets="everything", expected=0)
        self.c.call("start.set", dict(a, approve=self.c.call("start.set", a)["approve"]))
        self.new()
        real, tries = ticket_prepare._settle, []

        def settle(c, project):
            if project == "first":
                tries.append(1)
                c.put("ticket_fill", "half", dict(project=project, state="asked"))
                raise core.Error("wrong_revision")
            return real(c, project)
        events = lambda: self.c.db.execute("select count(*) from events where kind='prepare.deferred'").fetchone()[0]
        with patch.object(ticket_prepare, "_settle", settle):
            self.assertEqual(self.turn(), 1)
        self.assertEqual((self.row()["state"], len(tries), events(), self.c.get("ticket_fill", "half")), ("filled", 2, 1, None))
        show = lambda project: self.c.call("start.show", dict(project=project))["filling"].get("problem")
        self.assertEqual((show("first"), show("shop2")), ("wrong_revision", None))
        ticket_prepare.schedule(self.c)
        self.assertEqual((show("first"), events()), (None, 1))

    def test_the_text_of_the_ticket_is_not_kept(self):
        self.new()
        self.turn()
        for table in ("records", "events"):
            for (data,) in self.c.db.execute(f"select data from {table}"):
                self.assertNotIn("We open 9 to 13", data)

    def test_only_with_the_owners_agent_and_only_for_tickets_that_may_start(self):
        self.new("1")
        self.new("2", status="Later")
        self.new("3", who="NONE", login="stranger")
        self.turn_on(agent=None, hold=["Later"])
        self.sync()
        self.assertEqual(self.turn(), 0)
        self.turn_on(hold=["Later"])
        self.assertEqual(self.turn(), 1)
        self.assertEqual(self.turn(), 1)
        self.assertEqual(self.packets[0]["ticket"], self.of("1")["id"])

    def test_what_a_person_wrote_stays(self):
        self.new()
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(scope=["site/about.html"])))
        self.answers = [dict(fill=FILL)]
        self.turn()
        self.assertNotIn("scope", self.packets[0]["fill_in"])
        self.assertEqual(self.packets[0]["known"]["scope"], ["site/about.html"])
        self.assertEqual(self.of("1")["scope"], ["site/about.html"])
        self.assertEqual((self.row()["state"], self.row()["why"]), ("failed", "written_by_a_person"))

    def test_a_report_that_does_not_hold_up_changes_nothing(self):
        many = [dict(question=f"Q{n}?", recommendation="Yes") for n in range(4)]
        token = "gh" + "p_" + "a" * 36
        for n, (code, answer) in enumerate((
                ("scope_too_wide", dict(fill=dict(FILL, scope=["site/*"]))), ("scope_too_wide", dict(fill=dict(FILL, scope=["other/a"]))),
                ("still_incomplete", dict(fill=dict(FILL, verification=None))), ("invalid_report", "not json"),
                ("invalid_report", dict(fill=dict(FILL, verification={DONE: float("nan")}))),
                ("invalid_report", dict(fill={}, authorized=True)), ("written_by_a_person", dict(fill=dict(FILL, budget=dict(cash=9)))),
                ("invalid_risk", dict(fill=dict(FILL, risk="none"))), ("too_many_questions", dict(fill={}, ask=many)),
                ("report_holds_credential", dict(fill=dict(FILL, instructions=token)))), 1):
            self.new(str(n), title=f"Saturday hours {n}")
            # Saying it better settles a badly made report. Everything else is for a person at once.
            if code in ("written_by_a_person", "report_holds_credential"):
                self.answers = [answer, dict(fill=FILL)]
                self.turn()
                self.assertEqual(self.answers, [dict(fill=FILL)])
            else:
                self.insist(answer, str(n))
            self.assertEqual((self.row(str(n))["state"], self.row(str(n)).get("why")), ("failed", code))
            self.assertEqual(self.of(str(n))["scope"], [])
        self.assertEqual(self.c.all("question"), [])
        shown = self.c.call("start.show", dict(project="shop2"))["filling"]
        self.assertEqual((shown["counts"], len(shown["need_a_person"])), (dict(failed=10), 10))

    def test_a_refused_report_goes_back_once_with_the_reason(self):
        long = "The hours page shows Saturday " + "and the same again " * 15
        for n, (wrong, why, detail) in enumerate((
                (dict(fill=dict(FILL, acceptance=[DONE, long], verification={})), "invalid_acceptance", "at most 300 characters. Number 2 has 315."),
                (dict(fill=dict(FILL, acceptance=DONE)), "invalid_acceptance", "a list of at most 20 texts"),
                (dict(fill=dict(FILL, scope=["site/*"])), "scope_too_wide", "site/*"),
                (dict(fill=dict(FILL, scope=["site//hours.html"])), "still_incomplete", "invalid_scope"),
                (dict(fill=dict(FILL, verification={})), "still_incomplete", "unverified_acceptance (result number 1: no_verifier)"),
                (dict(fill=dict(FILL, verification={DONE: dict(path="site/about.html", contains="Sunday")})), "still_incomplete", "(result number 1: assertion_outside_scope)"),
                (dict(fill=dict(FILL, verification={DONE: dict(path="site/hours.html", contains="Friday")})), "nothing_would_change", "Name one that is not there yet"),
                (dict(fill=dict(FILL, verification={DONE: dict(path="site/hours.html", lacks="Sunday")})), "nothing_would_change", "with lacks one that has to go"),
                (dict(fill=dict(FILL, acceptance=["Friday shows", DONE], verification={**FILL["verification"], "Friday shows": dict(path="site/hours.html", contains="Friday", must_change=True)})),
                 "nothing_would_change", "or one with must_change"),
                # One that must change and is true already is enough, whatever else is true already or is not.
                (dict(fill=dict(FILL, acceptance=["Friday shows", "Hours show", DONE], verification={**FILL["verification"], "Hours show": dict(path="site/hours.html", contains="9-17"),
                                "Friday shows": dict(path="site/hours.html", contains="Friday", must_change=True)})), "nothing_would_change", "or one with must_change"),
                (dict(fill=dict(FILL, verification={DONE: dict(path="/site/hours.html", contains="Saturday 9-13")})), "invalid_verification_path", ""),
                (dict(fill=dict(FILL, verification={DONE: dict(path="site/hours.html", lacks="Friday 9-17")})), "only_what_is_gone", "has to stay, in site/hours.html"),
                (dict(fill=dict(FILL, scope=["site/hours.html", "site/about.html"], acceptance=["About", DONE], verification={"About": dict(path="site/about.html", contains="About"),
                                DONE: dict(path="site/hours.html", lacks="Friday 9-17")})), "only_what_is_gone", "has to stay, in site/hours.html"),
                (dict(fill=dict(FILL, verification={DONE: dict(path="site/hours.html", lacks="Friday 9-17", must_change=True)})), "only_what_is_gone", "has to stay, in site/hours.html"),
                # Nothing else in the same file stands in for a text that is there afterwards.
                *((dict(fill=dict(FILL, acceptance=["The page", DONE], verification={"The page": dict(path="site/hours.html", **other),
                                  DONE: dict(path="site/hours.html", lacks="Friday 9-17")})), "only_what_is_gone", "has to stay, in site/hours.html")
                  for other in (dict(equals="Saturday 9-13\n"), dict(sha256="0" * 64))),
                # That a file is there is too little for any result.
                (dict(fill=dict(FILL, acceptance=["The page", DONE], verification={"The page": dict(path="site/hours.html", exists=True),
                                DONE: dict(path="site/hours.html", lacks="Friday 9-17")})), "still_incomplete", "(result number 1: presence_only)"),
                ("not json", "invalid_report", "")), 1):
            with self.subTest(why=why, detail=detail):
                self.new(str(n), title=f"Saturday hours {n}")
                self.answers = [wrong, dict(fill=FILL)]
                self.turn()
                self.assertNotIn("refused", self.packets[-1])
                # Until the second try nobody has to do anything.
                self.assertEqual((self.row(str(n))["state"], self.of(str(n))["scope"]), ("queued", []))
                self.assertEqual(self.row(str(n))["runs"], 2, "The second try counts like any other, so there are three at most.")
                self.assertEqual(self.c.call("start.show", dict(project="shop2"))["filling"]["need_a_person"], [])
                self.turn()
                self.assertEqual(self.packets[-1]["refused"]["why"], why)
                self.assertIn(detail, self.packets[-1]["refused"]["detail"])
                self.assertEqual((self.row(str(n))["state"], self.gaps(str(n)), "refused" in self.row(str(n))), ("filled", [], False))

    def test_only_these_reasons_go_back_to_the_agent(self):
        """A new one belongs here only when nothing has happened yet and it is no wish for more than is allowed."""
        self.assertEqual(ticket_prepare.FORM, {
            "invalid_report", "invalid_assumptions", "too_many_questions", "invalid_question", "invalid_value", "invalid_scope",
            "invalid_acceptance", "invalid_instructions", "invalid_risk", "invalid_verification", "invalid_verification_path",
            "scope_too_wide", "still_incomplete", "nothing_would_change", "only_what_is_gone"})
        # What came up after the report was refused is another matter.
        self.new()
        self.turn()
        row = self.c.put("ticket_fill", self.of("1")["id"], dict(self.row(), state="queued", refused=dict(why="invalid_report", detail="", again=False)))
        ticket_prepare._failed(self.c, dict(prepares=row["id"], key=row["key"]), "scope_denied")
        self.assertEqual((self.row()["state"], self.row()["why"]), ("failed", "scope_denied"))

    def test_a_result_may_be_as_long_as_it_says(self):
        just = (DONE + " " + "and so on " * 40)[:ticket_prepare.LONG - 1] + "."
        self.new()
        self.answers = [dict(fill=dict(FILL, acceptance=[just], verification={just: FILL["verification"][DONE]}))]
        self.turn()
        self.assertEqual((len(just), self.row()["state"], self.of("1")["acceptance"]), (300, "filled", [just]))

    def test_what_was_wrong_is_told_without_secrets_and_paths(self):
        token = "gh" + "p_" + "a" * 36
        # Wherever a message gets its words from, a key in it goes to no agent.
        self.new("3", title="A third")
        with patch.object(ticket_prepare, "record", side_effect=core.Error("scope_too_wide", "Not " + token)):
            self.turn()
        self.assertEqual(self.row("3")["refused"], dict(why="scope_too_wide", detail="", again=True))
        self.turn()
        self.new("2", title="Another")
        launch = agents.launch
        with patch.object(agents, "launch", lambda c, t, workspace, slot: (launch(c, t, workspace, slot), Path(workspace["paths"]["prepare"], "report.json").unlink())):
            self.turn()
        self.assertEqual(self.row("2")["refused"], dict(why="invalid_report", detail="", again=True))

    def test_a_first_refusal_in_the_last_try_is_the_end(self):
        self.new()
        self.turn()
        self.mine()
        self.new(body="Show Sunday instead of Saturday.")
        self.answers = ["broken"] * 9
        self.c.put("ticket_fill", self.of("1")["id"], dict(self.row(), runs=ticket_prepare.RUNS - 1, key=None, text=ticket_start.text(self.of("1"))))
        before = len(self.packets)
        for _ in range(3):
            self.turn()
        self.assertEqual((self.row()["state"], self.row()["why"], len(self.packets) - before), ("failed", "invalid_report", 1))

    def test_what_is_refused_for_safety_goes_to_a_person_at_once(self):
        """A clean second report would hide that a password stands somewhere, or that an agent wanted more than it may."""
        token = "gh" + "p_" + "a" * 36
        p = self.c.need("project", "shop2")
        self.c.put("project", "shop2", dict(p, policy=dict(p["policy"], allowed_scope=["site/hours.html"])))
        for n, (code, bad) in enumerate((("report_holds_credential", dict(fill=dict(FILL, instructions=token))),
                                         ("question_cannot_be_sent", dict(fill={}, ask=[dict(question="Is this the Password: 1234?", recommendation="Yes")])),
                                         ("scope_denied", dict(fill=dict(FILL, scope=["site/about.html"]))),
                                         ("written_by_a_person", dict(fill=dict(FILL, budget=dict(cash=9))))), 1):
            with self.subTest(code=code):
                self.new(str(n), title=f"Saturday hours {n}")
                before = len(self.packets)
                self.answers = [bad, dict(fill=FILL)]
                for _ in range(3):
                    self.turn()
                self.assertEqual((len(self.packets) - before, self.answers), (1, [dict(fill=FILL)]))
                self.assertEqual((self.row(str(n))["state"], self.row(str(n))["why"], "refused" in self.row(str(n))), ("failed", code, False))
                self.assertIn(dict(ticket=self.of(str(n))["id"], why=code, tries=1), self.c.call("start.show", dict(project="shop2"))["filling"]["need_a_person"])
                self.assertEqual(self.of(str(n))["scope"], [])
        # So is a reason that nobody has thought of yet.
        self.new("9", title="Another one")
        with patch.object(ticket_prepare, "record", side_effect=core.Error("something_new")):
            self.turn()
        self.assertEqual((self.row("9")["state"], self.row("9")["why"]), ("failed", "something_new"))

    def test_another_text_is_a_new_start(self):
        self.new()
        self.answers = ["broken", "broken", dict(fill=FILL)]
        self.turn()
        self.new(body="Saturday and Sunday are missing.")
        self.turn()
        self.assertNotIn("refused", self.packets[1])
        self.assertEqual(self.row()["state"], "queued", "The first report about this text may be wrong once as well.")
        self.turn()
        self.assertEqual(self.row()["state"], "filled")

    def test_a_folder_may_change_with_all_that_is_in_it(self):
        self.answers = [dict(fill=dict(FILL, scope=["site/images/", "site/hours.html"]))]
        self.new()
        self.turn()
        self.assertEqual((self.of("1")["scope"], self.gaps()), (["site/images/*", "site/hours.html"], []))
        self.assertTrue(ticket_prepare.scopes.matches("site/images/new/a.png", self.of("1")["scope"]))

    def test_a_ticket_that_an_older_version_left_with_such_a_folder_goes_on(self):
        self.new()
        self.turn()
        old = ["site/images/", "site/hours.html"]
        self.c.put("ticket", self.of("1")["id"], dict(self.of("1"), scope=old))
        row = self.row()
        self.assertEqual(self.gaps(), ["invalid_scope"])
        # A person wrote it there. So it is theirs to put right.
        self.assertEqual((self.turn(), self.of("1")["scope"]), (1, old))
        self.c.put("ticket_fill", row["id"], dict(row, filled=dict(row["filled"], scope=core.digest(old))))
        self.answers = [dict(fill=dict(FILL, scope=old))]
        self.assertEqual((self.turn(), self.packets[1]["missing"]), (2, ["invalid_scope"]))
        self.assertEqual((self.of("1")["scope"], self.gaps()), (["site/images/*", "site/hours.html"], []))

    def test_one_text_that_shows_the_change_is_enough(self):
        kept = "Friday stays"
        for n, (how, file) in enumerate(((dict(path="site/hours.html", lacks="Friday 9-17"), "hours"), (dict(path="site/hours.html", contains="Saturday"), "hours"),
                                         (dict(path="site/hours.html", contains="Saturday", must_change=True), "hours"), (dict(path="site/new.html", lacks="Anything"), "new")), 1):
            with self.subTest(how=how):
                self.answers = [dict(fill=dict(FILL, scope=["site/hours.html", "site/new.html"], acceptance=[kept, DONE],
                                               verification={kept: dict(path=f"site/{file}.html", contains="Friday"), DONE: how}))]
                self.new(str(n), title=f"Saturday hours {n}")
                self.turn()
                self.assertEqual((self.row(str(n))["state"], self.gaps(str(n))), ("filled", []))

    def test_what_a_person_named_as_the_check_is_theirs_to_judge(self):
        """Every text is there already. Nobody wants it from the agent again, and a linked example may still show the change."""
        import ticket_refinement
        self.new()
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
            acceptance=[DONE], scope=["site/hours.html"], verification={DONE: dict(path="site/hours.html", contains="Friday")})))
        t, p = self.of("1"), self.c.need("project", "shop2")
        self.assertTrue(ticket_refinement.nothing_new(self.c, p, t))
        ticket_prepare._whole(self.c, t, dict(value="Customers see it"))
        with patch.object(ticket_refinement, "plan", return_value=dict(criteria=[dict(index=0, path="site/hours.html"), dict(index=0, link={})])):
            self.assertFalse(ticket_refinement.nothing_new(self.c, p, t))
            # A text that has to show a change of its own gets no help from an example.
            ticket_refinement.plan.return_value["criteria"][0]["must_change"] = True
            self.assertTrue(ticket_refinement.nothing_new(self.c, p, t))
            # Where only checks were named there is no text to compare.
            ticket_refinement.plan.return_value["criteria"][:] = [dict(index=0, checks=["opening-hours"])]
            self.assertFalse(ticket_refinement.nothing_new(self.c, p, t))
        with patch("delivery.heads", side_effect=core.Error("unavailable")):
            self.assertFalse(ticket_refinement.nothing_new(self.c, p, t))
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(verification={DONE: dict(path="site/hours.html", lacks="Friday")})))
        ticket_prepare._whole(self.c, self.of("1"), dict(value="Customers see it"))

    def told(self):
        import knowledge
        return knowledge.brief(self.c, self.of("1"), "implementation").get("looked_for")

    def test_whoever_does_the_work_sees_the_exact_text_that_an_agent_chose(self):
        fact = "Closed on Sunday"
        self.answers = [dict(fill=dict(FILL, scope=["site/hours.html", "site/about.html"], acceptance=[fact, DONE],
                                        verification={**FILL["verification"], fact: dict(path="site/about.html", equals="Closed\n")}))]
        self.new()
        self.assertIsNone(self.told())
        self.turn()
        self.assertEqual(self.told()["texts"], [dict(index=0, path="site/about.html", equals="Closed\n"),
                                                dict(index=1, **FILL["verification"][DONE])])
        self.assertIn("Never put one in, or write one differently, just for the check", self.told()["meaning"])
        # Only the names of checks: nothing that somebody would have to guess.
        self.c.put("ticket", self.of("1")["id"], dict(self.of("1"), verification={DONE: dict(path="site/hours.html", exists=True), fact: ["a-check"]}))
        self.c.put("ticket_fill", self.of("1")["id"], dict(self.row(), words=core.digest(self.of("1")["verification"])))
        self.assertIsNone(self.told())

    def test_what_a_person_expects_stays_out_of_the_brief(self):
        self.new()
        self.turn()
        self.assertIn("Saturday 9-13", str(self.told()))
        self.mine()
        self.assertIsNone(self.told())
        self.new(body="Show Sunday instead of Saturday.")
        self.answers = [dict(fill=self.shows("Sunday"))]
        self.turn()
        self.assertIsNone(self.told(), "Nobody has said yes yet.")
        # The words are still the agent's when somebody says yes to them. And the new try does not forget them.
        self.says("Yes")
        self.assertEqual(self.told()["texts"], [dict(index=0, path="site/hours.html", contains="Sunday")])
        self.assertNotIn("verification", self.c.call("explain", dict(ticket=self.of("1")["id"])).get("filled_in_by_agent", {}).get("fields", []))
        t = self.of("1")
        self.c.put("ticket", t["id"], dict(t, scope=[]))
        ticket_prepare.schedule(self.c)
        self.assertEqual((self.row()["state"], self.told()["texts"][0]["contains"]), ("queued", "Sunday"))

    def test_what_an_agent_only_copied_from_a_person_stays_out_too(self):
        """It sees the person's words under `known`, and a yes to all of them makes them no less private."""
        self.changed(dict(fill=dict(acceptance=[self.MINE, "Sunday shows"], verification={
            self.MINE: dict(path="site/hours.html", contains="Saturday 9-14"), "Sunday shows": dict(path="site/hours.html", contains="Sunday")})))
        self.says("Yes")
        self.assertEqual(self.told()["texts"], [dict(index=1, path="site/hours.html", contains="Sunday")])
        self.new(body="Show Monday as well.")
        self.answers = [dict(fill=dict(acceptance=["Monday shows", "Sunday shows", self.MINE], verification={
            "Monday shows": dict(path="site/hours.html", contains="Monday"), "Sunday shows": dict(path="site/hours.html", contains="Sunday"), self.MINE: dict(path="site/hours.html", contains="Saturday 9-14")}))]
        self.turn()
        self.says("Yes")
        # Its own words stay its own, also those that somebody has said yes to since.
        self.assertEqual(self.told()["texts"], [dict(index=0, path="site/hours.html", contains="Monday"), dict(index=1, path="site/hours.html", contains="Sunday")])

    def test_what_a_person_wants_gone_stays_out_of_the_brief_as_well(self):
        """The agent sees it under `known` and copies it, here for another result. What it found in the source itself is its own."""
        self.new()
        self.turn()
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
            acceptance=[self.MINE], verification={self.MINE: dict(path="site/hours.html", lacks="Friday 9-17")})))
        self.assertIsNone(self.told())
        self.new(body="Show Sunday instead of Friday.")
        self.answers = [dict(fill=dict(acceptance=["Friday is gone", "No dash is left", "Sunday shows"], verification={
            "Friday is gone": dict(path="site/hours.html", lacks="Friday 9-17"), "No dash is left": dict(path="site/hours.html", lacks="9-17"),
            "Sunday shows": dict(path="site/hours.html", contains="Sunday")}))]
        self.turn()
        self.says("Yes")
        self.assertEqual(self.told()["texts"], [dict(index=1, path="site/hours.html", lacks="9-17"), dict(index=2, path="site/hours.html", contains="Sunday")])

    def test_filling_in_something_else_does_not_make_the_check_the_agents(self):
        self.new()
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
            acceptance=[DONE], verification={DONE: dict(path="site/hours.html", contains="Saturday 9-13")}, scope=["site/hours.html"], value=" ")))
        self.c.put("ticket", t["id"], dict(self.of("1"), scope=[], value=None))
        self.answers = [dict(fill=dict(value="Customers see it", scope=["site/hours.html"]))]
        self.turn()
        self.assertEqual((self.row()["state"], self.told(), "words" in self.row()), ("filled", None, False))

    def test_a_ticket_that_an_older_version_got_ready_shows_its_texts_as_well(self):
        self.new()
        self.turn()
        self.c.put("ticket_fill", self.of("1")["id"], {k: v for k, v in self.row().items() if k not in ("rev", "words")})
        self.assertIn("Saturday 9-13", str(self.told()))
        self.new(body="Say on the hours page that we open on Saturday.")
        self.answers = [dict(fill=FILL)]
        self.turn()
        self.assertEqual((self.row()["state"], self.told()["texts"]), ("filled", [dict(index=0, **FILL["verification"][DONE])]))

    def test_the_guide_names_the_limits(self):
        for words in ("short, on one line", "it is gone afterwards", "each file with a `lacks` needs another entry with a `contains`", "has to show the change", "at most 20 entries with at most 250 characters each", "`site/images/*`", "`refused` says why"):
            self.assertIn(words, ticket_prepare.GUIDE)
        self.assertNotIn("@", ticket_prepare.GUIDE)

    def test_an_open_decision_is_asked_once_and_the_answer_finishes_the_ticket(self):
        ask = dict(question="Do we open on public holidays?", recommendation="No", options=["No", "Yes"], why="A wrong page loses customers.")
        self.answers = [dict(fill={}, ask=[ask]), dict(fill=FILL)]
        self.new()
        self.assertEqual(self.turn(), 1)
        q, = self.c.all("question")
        self.assertIn("question:" + q["id"], self.gaps())
        self.assertEqual((q["recommendation"], q["options"]), ("No", ["No", "Yes"]))
        self.assertEqual(self.turn(), 1)
        self.c.call("decision.answer", dict(question=q["id"], expected=q["rev"], answer=dict(answer="Yes, 10 to 12")))
        self.assertEqual(self.turn(), 2)
        self.assertEqual(self.packets[1]["decisions"][0]["answer"], dict(answer="Yes, 10 to 12"))
        self.assertIn("public holidays", self.packets[1]["decisions"][0]["question"])
        self.assertEqual(self.gaps(), [])

    def test_a_changed_text_is_read_again_and_replaces_only_what_the_agent_wrote(self):
        self.new()
        self.turn()
        self.new(body=BODY + " Until 14 in summer.")
        self.assertIn("source_changed", self.gaps())
        summer = "The hours page shows summer"
        self.answers = [dict(fill=dict(FILL, acceptance=[summer], verification={summer: dict(path="site/hours.html", contains="summer 9-14")}))]
        self.assertEqual(self.turn(), 2)
        self.assertEqual(self.packets[1]["filled_in_before"]["acceptance"], [DONE])
        self.assertEqual((self.of("1")["acceptance"], self.gaps()), ([summer], []))

    def test_a_persons_correction_is_theirs_from_then_on(self):
        self.new()
        self.turn()
        seen = self.c.call("explain", dict(ticket=self.of("1")["id"]))["filled_in_by_agent"]
        self.assertEqual(seen["fields"], sorted(FILL))
        self.assertEqual(self.c.all("decision"), [])  # What an agent wrote is never a person's answer.
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(scope=["site/about.html"], instructions="Use the footer.")))
        shown = self.c.call("explain", dict(ticket=t["id"]))["filled_in_by_agent"]["fields"]
        self.assertEqual(shown, ["acceptance", "value", "verification"])
        self.new(body=BODY + " Until 14 in summer.")
        self.answers = [dict(fill=FILL)]
        self.assertEqual(self.turn(), 2)
        self.assertEqual(self.packets[1]["known"], dict(scope=["site/about.html"], instructions="Use the footer."))
        # The text changed since. So the factory asks before it replaces anything, and shows no old words.
        q, = self.c.all("question")
        self.assertEqual((self.row()["state"], q["state"], self.packets[1]["changed_since"]), ("asked", "pending", True))
        self.assertIn('had set how to do it, which files may change. May this stand there instead? How to do it: `Add one row.`. '
                      'Which files may change: `site/hours.html`. Only a plain yes changes it.', q["question"])
        self.assertNotIn("footer", q["question"])
        self.assertIn("footer", str(q["evidence"]))
        self.assertEqual((self.of("1")["scope"], self.of("1")["instructions"]), (["site/about.html"], "Use the footer."))

    def test_the_agent_is_still_there_when_the_setting_comes_back(self):
        a = dict(project="shop2")
        for key, tickets in (("1", "ask"), ("2", "everything")):
            rule = self.c.need("ticket_start", "shop2")
            a.update(tickets=tickets, expected=rule["rev"])
            self.c.call("start.set", dict(a, approve=self.c.call("start.set", a)["approve"]))
            self.assertEqual(self.c.need("ticket_start", "shop2")["agent"], rule["agent"])
            self.offset += 5
            self.new(key, title="Hours " + key)
            self.assertEqual(self.turn(), int(tickets == "everything"))

    def test_how_to_tell_that_it_worked_stays_as_a_person_corrected_it(self):
        self.new()
        self.turn()
        t, mine = self.of("1"), {DONE: dict(path="site/hours.html", contains="Saturday 9:00-13:00")}
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(verification=mine)))
        self.new(body=BODY + " Until 14 in summer.")
        rest = {k: v for k, v in FILL.items() if k not in ("acceptance", "verification")}
        self.answers = [dict(fill=dict(rest, instructions="Add two rows."))]
        self.assertEqual(self.turn(), 2)
        self.assertEqual(self.packets[1]["known"], dict(acceptance=[DONE], verification=mine))
        t = self.of("1")
        self.assertEqual((t["verification"], t["instructions"], self.gaps()), (mine, "Add two rows.", []))

    MINE = "The hours page shows Saturday 9 to 14"

    @staticmethod
    def shows(day):
        result = "The hours page shows " + day
        return dict(acceptance=[result], verification={result: dict(path="site/hours.html", contains=day)})

    def mine(self):
        """A person puts their own words there."""
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
            acceptance=[self.MINE], verification={self.MINE: dict(path="site/hours.html", contains="Saturday 9-14")})))

    def changed(self, *answers):
        """A person set the result, then the text of the ticket changed, and the agent thinks that they no longer fit."""
        self.new()
        self.turn()
        self.mine()
        self.new(body="Show Sunday instead of Saturday.")
        self.answers = list(answers or [dict(fill=self.shows("Sunday"))])
        self.turn()

    def says(self, answer, *then, **more):
        q, = (q for q in self.c.all("question") if q["state"] == "pending")
        self.c.call("decision.answer", dict(question=q["id"], expected=q["rev"], answer=dict(answer=answer), **more))
        self.answers = list(then)
        self.turn()
        return q["question"]

    def shown(self):
        return self.row()["state"], self.of("1")["acceptance"], self.gaps()

    def test_a_plain_yes_puts_in_exactly_what_was_shown(self):
        self.changed(dict(fill={}, ask=[dict(question="Sunday as well?", recommendation="Yes")]))
        self.says("Yes", dict(fill=self.shows("Sunday")))
        self.assertEqual(self.shown()[:2], ("asked", [self.MINE]))
        asked = self.says("yes!", dict(fill=self.shows("nothing")))
        self.assertIn('The result: `The hours page shows Sunday` (check: `path: site/hours.html, contains: Sunday`). '
                      'Only a plain yes changes it. Recommended: Yes', asked)
        self.assertEqual(self.shown(), ("filled", ["The hours page shows Sunday"], []))
        # No agent had another word in it. And from now on it is the person's.
        self.assertEqual((len(self.packets), self.of("1")["verification"]), (3, self.shows("Sunday")["verification"]))
        self.assertNotIn("acceptance", self.c.call("explain", dict(ticket=self.of("1")["id"]))["filled_in_by_agent"]["fields"])

    def test_a_yes_is_good_for_once(self):
        self.changed()
        self.says("Yes")
        for again in (lambda: None, self.mine):  # The words they said yes to stay as well as their own.
            again()
            before = self.of("1")["acceptance"]
            self.new(body="Mention the parking. " + str(self.offset))
            self.answers = [dict(fill=self.shows("parking"))]
            self.turn()
            self.assertEqual(self.shown()[:2], ("asked", before))
            self.says("No", dict(fill={}))

    def test_a_yes_to_a_text_that_changed_since_changes_nothing(self):
        self.changed()
        self.new(body="Show Monday.")
        self.says("Yes", dict(fill=self.shows("Monday")))
        self.assertEqual(self.shown()[:2], ("asked", [self.MINE]))
        self.assertIn("Monday", self.says("As recommended"))
        self.assertEqual(self.shown(), ("filled", ["The hours page shows Monday"], []))

    def test_words_that_a_person_wrote_after_the_question_stay(self):
        self.changed()
        t, own = self.of("1"), self.shows("Sunday 11 to 12")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=own))
        self.says("Yes")
        self.assertEqual((self.of("1")["acceptance"], self.gaps(), len(self.packets)), (own["acceptance"], [], 2))

    def test_a_yes_never_reaches_what_was_not_shown(self):
        """The agent wanted to change more than a person's result. While the question waits, a person writes there."""
        self.changed(dict(fill=dict(self.shows("Sunday"), instructions="Rewrite both pages.", scope=["site/hours.html", "site/about.html"])))
        q, = self.c.all("question")
        self.assertNotIn("Rewrite", q["question"])
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(instructions="Touch nothing else.")))
        self.says("Yes", dict(fill=self.shows("Sunday")))
        t = self.of("1")
        self.assertEqual((t["instructions"], t["scope"], t["acceptance"]), ("Touch nothing else.", ["site/hours.html"], [self.MINE]))
        # The agent looked again and saw their words. Nothing is lost, it only takes another yes.
        self.assertEqual(self.packets[-1]["known"]["instructions"], "Touch nothing else.")
        self.says("Yes")
        self.assertEqual((self.shown(), self.of("1")["instructions"]), (("filled", ["The hours page shows Sunday"], []), "Touch nothing else."))

    def test_a_yes_changes_nothing_that_the_owner_approved_since(self):
        self.changed()
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(authorized=True)))
        self.says("Yes")
        t = self.of("1")
        self.assertEqual((t["acceptance"], t["authorized"], self.row()["state"], self.row()["why"]), ([self.MINE], True, "failed", "approved_since"))

    def test_only_a_plain_yes_is_one(self):
        for said in ("Yes", "yes!", " YES. ", "Yes, please", "Yes Yes", "As recommended.", "ok", "Yes.\nyes", "OK, thanks!", "Looks good"):
            self.assertTrue(ticket_prepare._yes(said.casefold()), said)
        for said in ("Yes?", "Sure?", "OK?", "~~Yes~~", "Yes \N{THUMBS DOWN SIGN}", "Yes, but later", "Yes. No.", "yes sunday", "looks good but shorter", "no", "", "?", "...", None):
            self.assertFalse(ticket_prepare._yes(said and said.casefold()), said)

    def test_the_new_words_are_shown_sign_by_sign(self):
        for value, shown in ((["site/shop/**", "site/app/__init__.py"], "`site/shop/**; site/app/__init__.py`"),
                             (dict(path="a.html", contains="<td>Sunday</td>"), "`path: a.html, contains: <td>Sunday</td>`"),
                             ("Run `make` first", "``Run `make` first``"), ("`make`", "`` `make` ``"), ("a ``` b", "```` a ``` b ````".replace("` a", "`a").replace("b `", "b`"))):
            self.assertEqual(ticket_prepare._code(value), shown)
        # A check that belongs to no shown result is not left out.
        both = dict(acceptance=["A"], verification={"A": ["x"], "B": ["y"]})
        self.assertEqual(list(ticket_prepare._new(["acceptance", "verification"], both)), ["The result: `A`.", "How to check the result: `A: x, B: y`."])

    def test_a_question_that_nothing_would_send_goes_to_a_person(self):
        self.new()
        self.answers = [dict(fill={}, ask=[dict(question="Should it say Password: here?", recommendation="Yes")])]
        self.turn()
        self.assertEqual((self.row()["state"], self.row()["why"], self.c.all("question")), ("failed", "question_cannot_be_sent", []))

    def test_a_no_keeps_what_a_person_wrote(self):
        self.changed()
        self.says("No, keep it", dict(fill=dict(instructions="Leave Saturday.")))
        self.assertEqual((self.shown(), self.of("1")["instructions"]), (("filled", [self.MINE], []), "Leave Saturday."))
        # It still counts when the text changes once more.
        self.new(body="Mention the parking.")
        self.answers = [dict(fill=self.shows("parking"))]
        self.turn()
        self.assertEqual(self.shown()[:2], ("asked", [self.MINE]))

    def test_an_agent_that_does_not_take_a_no_goes_to_a_person(self):
        self.changed()
        self.says("No! Saturday stays, only add a line.", dict(fill=self.shows("Sunday")))
        self.assertEqual((self.shown()[:2], self.row()["why"]), (("failed", [self.MINE]), "written_by_a_person"))

    def test_an_answer_that_is_neither_leads_to_another_question(self):
        self.changed()
        self.says("Sunday, but only 10 to 12", dict(fill=self.shows("Sunday 10 to 12")))
        self.assertEqual(self.packets[2]["decisions"][0]["answer"], dict(answer="Sunday, but only 10 to 12"))
        self.assertEqual(self.shown()[:2], ("asked", [self.MINE]))
        self.assertIn("Sunday 10 to 12", self.says("Yes"))
        self.assertEqual(self.shown(), ("filled", ["The hours page shows Sunday 10 to 12"], []))

    def test_an_agents_yes_allows_nothing_and_does_not_go_on_forever(self):
        self.changed()
        while [q for q in self.c.all("question") if q["state"] == "pending"]:
            self.says("Yes", dict(fill=self.shows("Sunday")), respondent_kind="agent")
            self.assertEqual(self.of("1")["acceptance"], [self.MINE])
            self.assertLess(len(self.packets), 9)
        self.assertEqual(len(self.packets), 1 + 1 + ticket_prepare.RUNS)
        self.assertEqual([(x["ticket"], x["why"]) for x in self.c.call("start.show", dict(project="shop2"))["filling"]["need_a_person"]],
                         [(self.of("1")["id"], "tries_used_up")])
        # Another text is another chance.
        self.new(body="Show Monday.")
        self.answers = [dict(fill=self.shows("Monday"))]
        self.turn()
        self.assertEqual(self.row()["state"], "asked")

    def test_questions_that_no_answer_settles_end_with_a_person(self):
        self.new()
        self.answers = [dict(fill={}, ask=[dict(question="Which day?", recommendation="Sunday")])]
        self.turn()
        for n in range(1, ticket_prepare.RUNS):
            self.says("Not sure", dict(fill={}, ask=[dict(question=f"Which day, {n}?", recommendation="Sunday")]))
        self.assertEqual(self.row()["state"], "asked")
        self.says("Still not sure")
        self.assertEqual((self.row()["state"], self.row()["why"], len(self.packets)), ("failed", "tries_used_up", ticket_prepare.RUNS))

    def test_nobody_is_asked_about_what_they_cannot_see_or_what_would_not_hold(self):
        self.new()
        self.turn()
        self.mine()
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(instructions="By hand.")))
        for fill, why in ((dict(instructions="x" * ticket_prepare.SHOWN), "written_by_a_person"),
                          (dict(instructions="Turn it \u202eround"), "written_by_a_person"),
                          (dict(verification={"The hours page shows Sunday": ["no-such-check"]}), "still_incomplete")):
            with self.subTest(fill=str(fill)[:50]):
                self.new(body="Another text " + str(self.offset))
                answer = dict(fill=dict(self.shows("Sunday"), **fill))
                if why == "still_incomplete":
                    self.insist(answer)
                else:
                    self.answers = [answer]
                    self.turn()
                self.assertEqual((self.shown()[:2], self.row()["why"], self.c.all("question")), (("failed", [self.MINE]), why, []))

    def test_chat_shows_the_whole_question_with_its_number(self):
        self.changed(dict(fill=self.shows("Sunday" + " and Monday" * 24)))
        q, = self.c.all("question")
        self.assertGreater(len(q["question"]), 600)
        self.c.put("route", "chat", dict(project="shop2", provider="slack", enabled=True, actions=["notify"], members={}, channel="C1", owned=True))
        sent = []
        with patch.object(signals, "send", side_effect=lambda c, r, action, key, b, **_: sent.append(signals.outbound(r, action, b, key))):
            signals.notify(self.c, self.c.need("route", "chat"), dict(question=q["id"]))
        self.assertEqual(sent[0][1]["text"], f"{q['question']} [{q['id']} rev {q['rev']}]")

    def test_repeating_what_a_person_wrote_is_no_change(self):
        self.new()
        t, wide = self.of("1"), ["site/about.html", "site/hours.html"]
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(scope=wide)))
        self.answers = [dict(fill=dict(FILL, scope=wide))]
        self.turn()
        self.assertEqual((self.row()["state"], self.gaps()), ("filled", []))
        self.assertNotIn("scope", self.row()["filled"])

    def test_a_key_in_a_comment_or_an_answer_goes_to_no_agent(self):
        token = "AK" + "IA" + "A" * 16
        self.comments = [dict(created_at="2026-01-01T00:00:00Z", body=text, author_association="MEMBER") for text in ("Use " + token, "See the footer")]
        self.answers = [dict(fill={}, ask=[dict(question="Which feed?", recommendation="Ours")])]
        self.new()
        self.turn()
        self.assertEqual(([n["text"] for n in self.packets[0]["comments"]], self.packets[0]["comments_with_a_credential"]), (["See the footer"], 1))
        q, = self.c.all("question")
        self.c.call("decision.answer", dict(question=q["id"], expected=q["rev"], answer=dict(answer="The one with " + token)))
        self.assertEqual(self.turn(), 2)
        self.assertNotIn(token, json.dumps(self.packets))
        self.assertIn("held a credential", self.packets[1]["decisions"][0]["answer"])
        self.assertEqual(self.gaps(), [])

    def test_a_title_that_was_left_out_goes_to_no_agent(self):
        self.new(title="Use AK" + "IA" + "A" * 16 + ", password=x")
        self.new("2", title="Offer a risk-free trial")
        self.turn()
        self.turn()
        self.assertEqual((self.row()["why"], self.row("2")["state"]), ("ticket_holds_credential", "filled"))
        self.assertEqual([p["title"] for p in self.packets], ["Offer a risk-free trial"])

    def test_the_setting_or_the_ticket_changes_while_the_agent_works(self):
        self.new()
        self.meanwhile = lambda: self.turn_on(agent=None)
        self.turn()
        self.assertEqual(self.of("1")["scope"], [])
        self.assertEqual(self.error, "prepare_not_approved")
        self.meanwhile = None
        self.turn_on()
        self.assertEqual((self.row()["state"], self.row()["runs"]), ("waiting", 0))
        self.assertEqual(self.turn(), 1)
        self.offset += 300
        self.sync()  # Without a recent read of the tracker nothing starts.
        self.assertEqual(self.turn(), 2)
        self.assertEqual(self.gaps(), [])

    def test_a_job_that_an_older_version_suspended_costs_no_try(self):
        self.new()
        ticket_prepare.schedule(self.c)
        job, = self.jobs()
        work.transition(self.c, job, "suspended", "scope")
        self.turn()
        self.assertEqual((self.row()["state"], self.row()["runs"]), ("waiting", 0))
        self.offset += 300
        self.sync()
        self.assertEqual(self.turn(), 1)
        self.assertEqual(self.gaps(), [])

    def test_a_ticket_waits_for_an_agent_at_its_limit_and_costs_no_try(self):
        self.new()
        self.new("2", title="Another")

        def spent():
            raise core.Error("quota", "used up")

        self.meanwhile = spent
        self.assertEqual((self.turn(), self.error), (1, "quota"))
        job, = self.jobs()
        self.assertEqual((job["state"], work.counted(job), work.blockers(self.c, job)), ("ready", 0, ["agent_limit"]))
        self.assertEqual((self.turn(), [t["id"] for t in self.jobs()]), (1, [job["id"]]))
        self.meanwhile = None
        self.offset += 600
        self.sync()
        self.assertEqual(self.turn(), 2)
        self.assertEqual(self.c.need("ticket", job["id"])["state"], "completed")
        self.assertEqual(self.turn(), 3)
        self.assertEqual([(self.row(k)["state"], self.row(k)["runs"]) for k in ("1", "2")], [("filled", 1)] * 2)

    def test_nothing_is_queued_while_the_agent_rests(self):
        self.new()
        rest = dict(revision=1, since=core.now(), times=0, until=core.now() + 300)
        self.c.put("agent_limit", "reader", rest)
        self.assertEqual((self.turn(), self.jobs(), self.row()), (0, [], {}))
        self.offset += 300
        self.sync()
        self.assertEqual(self.turn(), 1)

    def test_a_job_that_an_older_version_stopped_at_the_limit_costs_no_try(self):
        self.new()
        ticket_prepare.schedule(self.c)
        job, = self.jobs()
        work.transition(self.c, job, "suspended", "quota")
        ticket_prepare.schedule(self.c)
        self.assertEqual((self.row()["state"], self.row()["runs"]), ("waiting", 0))

    def test_a_text_the_factory_has_not_read_yet_waits_for_the_next_read(self):
        self.new()
        self.issue("1", body="Something else")
        self.assertEqual(self.turn(), 0)
        self.assertEqual(self.error, "ticket_changed")
        self.sync()
        self.assertEqual(self.turn(), 1)
        self.assertEqual(self.packets[0]["text"], "Something else")

    def test_tries_and_time_have_an_end(self):
        self.new()
        self.answers = ["broken"] * 9
        for _ in range(5):
            self.turn()
        self.assertEqual(len(self.packets), 2)
        self.new("2", title="Another")
        self.turn_on(limits=dict(ticket_seconds=900, day_seconds=900))
        before = len(self.packets)
        with patch.object(ticket_start.Usage, "of", return_value=dict(tickets=set(), seconds=400, cash=0)):
            self.turn()
        self.assertEqual(len(self.packets), before)

    def test_a_tracker_that_does_not_answer_is_tried_again_and_then_left_to_a_person(self):
        self.new()
        working, calls = self.reply, []

        def down(*_):
            calls.append(1)
            raise core.Error("unavailable")

        for _ in range(6):
            self.reply = down
            self.turn()
            self.offset += 3600
            self.reply = working  # The list still works.
            self.sync()
        self.assertEqual((len(calls), self.packets), (ticket_prepare.RUNS, []))
        self.assertEqual(self.c.call("start.show", dict(project="shop2"))["filling"]["need_a_person"],
                         [dict(ticket=self.of("1")["id"], why="unavailable", tries=3)])
        self.new("2", title="Another")
        self.assertEqual(self.turn(), 1)

    def test_reading_takes_time_from_the_day_and_is_not_a_ticket(self):
        self.new()
        self.turn()
        used = ticket_start.Usage(self.c).of("shop2")
        self.assertEqual(len(used["tickets"]), 0)
        self.assertIn("shop2", ticket_start.Usage(self.c).projects)

    def test_only_an_unmetered_agent_for_this_project(self):
        for extra in (dict(roles=["implementation"]), dict(projects=["shop"])):
            self.c.call("profile.put", dict(dict(id="bad" + str(len(extra)) + next(iter(extra)), provider="external", roles=["foreman"],
                                                 projects=["shop2"], image=IMAGE, authorized=True, argv=["true"],
                                                 expires=core.now() + 10**6), **extra))
        for profile in ("bad1roles", "bad1projects", "nobody"):
            with self.assertRaises(core.Error):
                self.turn_on(agent=dict(profile=profile, revision=1, until=core.now() + 999, seconds=60))


# The inherited cases already run in their own module.
for name in [n for n in dir(Case) if n.startswith("test_")]:
    setattr(Case, name, None)


def load_tests(loader, *_):
    return loader.loadTestsFromTestCase(Prepare)


if __name__ == "__main__":
    unittest.main()
