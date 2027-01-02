"""Another agent looks at every finished change. What it finds goes back to work, and no person is asked. Agents run without their container."""
import difflib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_runtime import IMAGE
import test_ticket_agent as shared
from test_ticket_agent import agents, core, signals, ticket_start, work

sys.path.insert(0, str(shared.Path(__file__).resolve().parents[1] / "engine"))
try:
    import agent_limit
    import delivery
    import intake
    import second_look
    import standing
    import ticket_prepare
    import ticket_voice
finally:
    sys.path.pop(0)

# One program for both. Each start takes the next thing to do from a file, and leaves there what it was given.
AGENT = """import json, pathlib, sys
told, file = json.load(sys.stdin), pathlib.Path(sys.argv[1])
book = json.loads(file.read_text())
looks = told["work"]["source"] == "second_look"
todo = book["looks" if looks else "works"]
do = todo.pop(0) if todo else {}
if looks:
    root = next(pathlib.Path().glob("look-*"))
    given = json.loads((root / "ticket.json").read_text())
    book["saw"].append(dict(given, diff=(root / "change.diff").read_text(), guide=(root / "README.md").read_text(),
        listed=(root / "left_out.txt").read_text() if (root / "left_out.txt").exists() else None,
        files={p.relative_to(root / "source").as_posix(): p.read_text() for p in (root / "source").rglob("*") if p.is_file()}))
    fine = dict(ticket=given["ticket"], asked="fine", broken="fine", extra="fine", findings=[])
    (root / "report.json").write_text(do if isinstance(do, str) else json.dumps({**fine, **do}))
else:
    page = pathlib.Path("site/hours.html")
    book["worked"].append(dict(found=told.get("untrusted_second_look"), before=page.read_text()))
    if isinstance(do, dict) and do:
        page, do = pathlib.Path("site/about.html"), do["about"]
    page.write_text("Friday 9-17\\nSaturday 9-13\\n" if do == {} else do)
file.write_text(json.dumps(book))
if do == "fail":
    sys.exit(3)
print(json.dumps(dict(outcome="edited", usage=dict(input_tokens=100, output_tokens=7))))"""

CUT = dict(asked="wrong", findings=[dict(question="asked", file="site/hours.html", what="The line for Saturday lacks\n the closing time.")])
FOUND = [dict(question="asked", file="site/hours.html", what="The line for Saturday lacks the closing time.")]
WORDS = "Saturday is missing. We open 9 to 13."


class Case(shared.Case):
    look = None

    def setUp(self):
        super().setUp()
        self.agent("writer", roles=["implementation"])
        self.agent("reader", roles=["foreman"], projects=["docs"])
        self.set(**self.setting())
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True, paused=False))
        self.enterContext(patch.object(agents, "qualified", lambda *_: True))
        self.enterContext(patch.object(work, "room", lambda *_: True))  # However busy the machine is that runs this.
        self.comments = []
        self.sync()
        self.complete()
        self.plan()
        self.c.commit()

    def setting(self):
        return dict(agent=dict(profile="reader", revision=self.c.need("profile", "reader")["rev"], until=core.now() + 10**5, seconds=600),
                    **({} if self.look is None else dict(look=self.look)))

    def contain(self):
        self.book = self.c.home / "book.json"
        self.enterContext(patch.object(agents, "native", lambda *a: self.meanwhile(a[2]) or ([sys.executable, "-ISc", AGENT, str(self.book)], None)))
        self.enterContext(patch.object(agents.checks, "private_docker", lambda: ""))

    def meanwhile(self, spec):
        """Something happens while an agent works."""

    def during(self, act):
        """Do this once, while the change is being looked at."""
        def meanwhile(spec):
            if spec["work"]["source"] == "second_look":
                self.meanwhile = lambda spec: None
                act()
        self.meanwhile = meanwhile

    def plan(self, looks=(), works=()):
        self.book.write_text(json.dumps(dict(looks=list(looks), works=list(works), saw=[], worked=[])))

    def another(self, n, looks=()):
        """One more ticket, and an agent that can do it."""
        done = f"The page shows day {n}"
        self.complete(str(n), acceptance=[done], verification={done: dict(path="site/hours.html", contains=f"Day {n}")})
        self.plan(looks, [f"Friday 9-17\nDay {n}\n"])
        return str(n)

    def issue(self, key, **fields):
        return super().issue(key, **{"title": "Saturday hours", "body": WORDS, **fields})

    def reply(self, c, r, path, body=None, *_):
        if path.endswith("/comments?per_page=100"):
            return self.comments
        return super().reply(c, r, path, body)

    def go(self, key="1", **fields):
        """One start of the ticket, as the service makes it."""
        self.offset += 5
        self.sync()
        with patch.object(signals, "http", side_effect=self.reply):
            try:
                self.c.call("run", dict(ticket=self.of(key)["id"], **fields))
            except core.Error as e:
                self.c.lock()
                self.error = e.code
        return self.of(key)

    def read(self, what):
        return json.loads(self.book.read_text())[what]

    def last(self, key="1"):
        return second_look.last(self.c, self.of(key)["id"])

    def shown(self):
        return self.c.call("start.show", dict(project="docs"))["look"]

    def jobs(self):
        return [t for t in self.c.all("ticket") if standing.judges(t)]

    def page(self):
        """What people get."""
        return delivery.git(self.c.need("project", "docs")["mirrors"]["site"], "show", "main:hours.html")


class Looks(Case):
    def test_a_change_that_is_fine_goes_out_and_nobody_hears_of_it(self):
        t = self.go()
        self.assertEqual((t["state"], t["tries"], self.page()), ("completed", 1, "Friday 9-17\nSaturday 9-13"))
        saw, = self.read("saw")
        self.assertEqual((saw["ticket"], saw["title"], saw["acceptance"], saw["before"]), (t["id"], "Saturday hours", ["The page shows Saturday"], []))
        self.assertIn("+Saturday 9-13\n", saw["diff"])
        self.assertIn("after/site/hours.html", saw["diff"])
        self.assertEqual(saw["files"]["site/hours.html"], "Friday 9-17\nSaturday 9-13\n")
        job, = self.jobs()
        self.assertEqual((job["state"], job["role"], job["tries"]), ("completed", "foreman", 1))
        # It takes time from the day and is not another ticket.
        show = self.c.call("start.show", dict(project="docs"))
        self.assertEqual(show["last_day"]["tickets"], 1)
        look = show["look"]
        self.assertEqual((look["on"], look["results"], look["not_looked"], look["tickets_with_a_fault"]), (True, dict(fine=1), {}, {}))
        self.assertEqual((look["usage"], look["latest"]), (dict(input=100, output=7), []))
        self.assertEqual(self.c.all("question"), [])
        # A release of what is there already has no change to look at.
        self.assertIsNone(second_look.look(self.c, dict(t, title="As it is", release_request=dict(revision=1)), self.c.need("attempt", t["last_attempt"])))
        # Neither has one that has to stay as it was looked at on another branch.
        self.assertIsNone(second_look.look(self.c, dict(t, title="From there", lane_source=dict(ticket="T")), self.c.need("attempt", t["last_attempt"])))
        self.assertEqual(len(self.jobs()), 1)
        self.offset += 31 * 86400
        self.assertEqual(self.shown()["results"], {})

    def test_what_is_wrong_goes_back_to_work_with_what_was_found(self):
        short = "Friday 9-17\nSaturday 9-13 (closing time?)\n"
        self.plan([CUT], [short])
        t = self.go()
        self.assertEqual((t["state"], t["cause"], t["tries"], t["attempt"]), ("repair", "second_look", 1, None))
        self.assertEqual(self.page(), "Friday 9-17")
        told = work.explain(self.c, t)
        self.assertEqual((told["eligible"], told["second_look"]["findings"]), (True, FOUND))
        self.assertEqual((self.shown()["latest"][0]["findings"], self.shown()["tickets_with_a_fault"]), (FOUND, dict(open=1)))
        t = self.go()
        self.assertEqual((t["state"], t["tries"], self.page()), ("completed", 2, "Friday 9-17\nSaturday 9-13"))
        first, second = self.read("worked")
        self.assertEqual((first["found"], second["before"]), (None, short))  # It goes on from its own change.
        self.assertEqual(second["found"], dict(meaning=second_look.MEANING, findings=FOUND))
        self.assertEqual(self.read("saw")[1]["before"], [dict(FOUND[0], same_change=False)])
        self.assertEqual((self.shown()["results"], self.shown()["tickets_with_a_fault"]), (dict(wrong=1, fine=1), dict(changed=1)))
        self.assertEqual(second_look.notes(self.c, self.of("1")), {})
        self.assertEqual(self.c.call("start.show", dict(project="docs"))["last_day"]["tickets"], 1)

    def test_whoever_made_it_can_keep_it_and_then_another_look_decides(self):
        self.plan([CUT])
        self.assertEqual(self.go()["state"], "repair")
        self.assertEqual((self.go()["state"], len(self.read("saw"))), ("completed", 2))
        self.assertEqual(self.read("saw")[1]["before"], [dict(FOUND[0], same_change=True)])
        self.assertEqual(self.shown()["tickets_with_a_fault"], dict(kept_after_another_look=1))

    def test_a_fault_after_which_nobody_looked_went_out(self):
        """Whether the change was kept or altered: no second look found it right."""
        for n, works in enumerate(([], ["Friday 9-17\nDay 3\n", "Friday 9-17\nDay 3, closed at noon\n"]), 2):
            with self.subTest(altered=bool(works)):
                key = self.another(n, [CUT, "fail", "fail"])
                if works:
                    self.plan([CUT, "fail", "fail"], works)
                else:
                    self.plan([CUT, "fail", "fail"], [f"Friday 9-17\nDay {n}\n"] * 2)
                self.assertEqual(self.go(key)["state"], "repair")
                self.assertEqual((self.go(key)["state"], self.last(key)["state"]), ("completed", "not_looked"))
                self.assertEqual(self.shown()["tickets_with_a_fault"], dict(went_out=n - 1))

    def patch(self, text):
        before = "Friday 9-17\n"
        return "diff --git a/hours.html b/hours.html\n" + "".join(difflib.unified_diff(
            before.splitlines(True), text.splitlines(True), "a/hours.html", "b/hours.html"))

    def test_ready_made_edits_start_from_the_base_again(self):
        done = "The page shows Sunday"
        self.plan([CUT])
        t = self.c.call("ticket.submit", dict(
            project="docs", title="Sunday", scope=["site/hours.html"], acceptance=[done], authorized=True, profile="offline",
            verification={done: dict(path="site/hours.html", contains="Sunday")},
            edits=[{"site": self.patch("Friday 9-17\nSunday\n")}, {"site": self.patch("Friday 9-17\nSunday 9-12\n")}]))["id"]
        run = lambda: self.c.call("run", dict(ticket=t))
        first = run()
        self.assertEqual((first["state"], first["cause"], first["checkpoint"]), ("repair", "second_look", None))
        self.assertEqual((run()["state"], self.page(), len(self.read("saw"))), ("completed", "Friday 9-17\nSunday 9-12", 2))

    def test_a_change_that_stays_wrong_never_goes_out(self):
        self.plan([CUT] * 9)
        for _ in range(4):
            t = self.go()
        self.assertEqual((t["state"], t["tries"], len(self.read("saw")), self.page()), ("repair", 4, 4, "Friday 9-17"))
        self.assertEqual(work.blockers(self.c, t), ["attempt_limit"])
        self.assertEqual({t["state"] for t in self.jobs()}, {"completed"})
        self.offset += 400
        self.assertTrue(ticket_voice._stopped(self.c, t))
        self.assertEqual(ticket_voice._text(self.c, t, [], []), (ticket_voice.LOOKED, {}))

    def test_what_nobody_could_tell_goes_on_and_is_not_called_fine(self):
        self.plan([dict(broken="cannot_tell")])
        self.assertEqual((self.go()["state"], getattr(self, "error", None)), ("completed", None))
        self.assertEqual((self.last()["state"], self.last()["answers"]["broken"], self.shown()["results"]), ("cannot_tell", "cannot_tell", dict(cannot_tell=1)))

    def test_what_is_missing_to_tell_can_be_said(self):
        t, gap = dict(id="MW-1"), dict(question="broken", what="The browser tests are not in the source.")
        report = dict(ticket="MW-1", asked="fine", broken="cannot_tell", extra="fine", findings=[gap])
        read = lambda **more: second_look.read(t, json.dumps({**report, **more}))
        self.assertEqual((read()["state"], read()["findings"]), ("cannot_tell", [gap]))
        self.assertEqual(read(findings=[])["findings"], [])
        both = [gap, dict(question="asked", what="Sunday is missing.")]
        self.assertEqual((read(asked="wrong", findings=both)["state"], len(read(asked="wrong", findings=both)["findings"])), ("wrong", 2))
        for wrong in (dict(findings=both), dict(asked="wrong"), dict(broken="fine"), dict(asked="wrong", findings=[gap]), dict(extra="wrong", findings=both)):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(core.Error, "invalid_report"):
                read(**wrong)

    def test_a_look_that_did_not_happen_is_counted_and_holds_nothing_up(self):
        for n, (looks, why, starts) in enumerate((
                (["fail"] * 3, "agent_failed", 2), (["{}"] * 3, "invalid_report", 2), (["fail", {}], None, 2),
                ([dict(CUT, asked="fine")] * 3, "invalid_report", 2), ([dict(asked="wrong")] * 3, "invalid_report", 2),
                ([dict(ticket="MW-other")] * 3, "invalid_report", 2), ([dict(CUT, findings=FOUND * 6)] * 3, "invalid_report", 2),
                ([dict(CUT, findings=[dict(FOUND[0], what="x" * 601)])] * 3, "invalid_report", 2), ([dict(asked="good")] * 3, "invalid_report", 2),
                ([dict(CUT, findings=[dict(FOUND[0], what="The key is AKIA" + "ABCDEFGHIJKLMNOP")])] * 3, "private_file", 1)), 2):
            with self.subTest(why=why, looks=looks[0]):
                key = self.another(n, looks)
                self.assertEqual(self.go(key)["state"], "completed")
                self.assertEqual((self.last(key)["state"], self.last(key).get("why"), len(self.read("saw"))),
                                 ("not_looked" if why else "fine", why, starts))
        self.assertEqual((self.shown()["results"], self.shown()["not_looked"]), (dict(not_looked=9, fine=1), dict(agent_failed=1, invalid_report=7, private_file=1)))
        self.assertEqual({t["state"] for t in self.jobs()}, {"completed", "cancelled"})

    def test_an_agent_that_rests_or_a_day_that_is_used_up_costs_no_start(self):
        reader = self.c.need("profile", "reader")
        with patch.object(agent_limit, "waiting", lambda c, names, active: dict(reason="agent_limit") if names == ["reader"] else None):
            self.assertEqual((self.go()["state"], getattr(self, "error", None)), ("completed", None))
        self.assertEqual((self.last()["why"], self.read("saw"), reader["rev"]), ("agent_limit", [], self.c.need("profile", "reader")["rev"]))
        self.another(2)
        self.set(limits=dict(day_seconds=900 + 100, ticket_seconds=900))
        self.assertEqual((self.go("2")["state"], self.last("2")["why"], self.read("saw")), ("completed", "start_day", []))

    def test_a_look_leaves_room_for_reported_errors_and_is_no_other_ticket(self):
        self.assertEqual(self.go()["state"], "completed")
        self.set(limits=dict(day_seconds=2000, ticket_seconds=900))
        for n, (reported, why) in enumerate((({"docs"}, "start_day"), (set(), None)), 2):
            with self.subTest(reported), patch.object(ticket_start.Usage, "reported", reported):
                self.assertEqual((self.go(self.another(n))["state"], self.last(str(n)).get("why")), ("completed", why))
        self.set(limits=dict(day_seconds=9000, day_tickets=3))
        key = self.another(4)
        self.assertEqual(work.blockers(self.c, self.of(key)), ["authorization", "start_day"])
        self.c.call("ticket.revise", dict(ticket=self.of(key)["id"], expected=self.of(key)["rev"], changes=dict(authorized=True, profile="writer")))
        t = self.go(key)
        self.assertEqual((t["state"], t["cause"], self.last(key).get("state")), ("completed", "release active", "fine"), getattr(self, "error", None))

    def test_a_limit_that_was_lowered_during_the_day_takes_no_look_away(self):
        for n in (1, 2):
            self.assertEqual(self.go(str(n) if n == 1 else self.another(n))["state"], "completed")
        self.set(limits=dict(day_tickets=1))
        key = self.another(3)
        self.assertEqual(work.blockers(self.c, self.of(key)), ["authorization", "start_day"])
        self.c.call("ticket.revise", dict(ticket=self.of(key)["id"], expected=self.of(key)["rev"], changes=dict(authorized=True, profile="writer")))
        self.assertEqual((self.go(key)["state"], self.last(key).get("state"), self.last(key).get("why")), ("completed", "fine", None))

    def test_an_agent_that_the_owner_took_back_is_not_asked(self):
        p = self.c.need("profile", "reader")
        self.c.put("profile", "reader", dict(p, enabled=False))
        self.assertEqual((self.go()["state"], self.last()["why"], self.jobs()), ("completed", "not_approved", []))
        self.assertEqual((self.shown()["on"], self.shown()["why"]), (False, second_look.OFF["not_approved"]))

    def test_it_works_in_the_place_of_the_ticket_that_waits(self):
        self.complete("2", scope=["site/other.html"], acceptance=["Another page"], verification={"Another page": dict(path="site/other.html", contains="x")})
        for kind, key in (("system", "instance"), ("worker", "local")):
            self.c.put(kind, key, dict(self.c.need(kind, key), slots=1))
        self.c.commit()
        seen = []

        def count():
            s, other = self.c.need("system", "instance"), self.of("2")
            seen.append((len([a for a in self.c.all("attempt") if a["state"] == "active"]), work.occupied(self.c, other)))
            self.c.put("system", "instance", dict(s, slots=2))
            self.c.put("worker", "local", dict(self.c.need("worker", "local"), slots=2))
            seen.append(work.occupied(self.c, other))
        self.during(count)
        self.assertEqual((self.go()["state"], self.last()["state"]), ("completed", "fine"))
        self.assertEqual(seen, [(2, ["worker_busy", "capacity"]), []])

    def test_what_holds_back_new_work_does_not_hold_back_the_look(self):
        """The ticket was admitted before. Its change would otherwise go out without a look."""
        ask = second_look._ask

        def asked(c, *rest):
            s = c.need("system", "instance")
            c.put("system", "instance", dict(s, paused=True, slots=1))
            c.put("proof", "elsewhere", dict(project="other", state="running", candidate="elsewhere", start=core.now()))
            return ask(c, *rest)
        t = self.of("1")
        # Files anywhere in the project: that is also where the report lies.
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(scope=["*"])))
        with patch.object(second_look, "_ask", asked):
            self.go()
        self.assertEqual((self.last()["state"], self.last().get("why")), ("fine", None))

    def test_the_time_of_the_look_is_not_the_tickets_time(self):
        self.during(lambda: setattr(self, "offset", self.offset + 200))
        look, waiting = second_look.look, []

        def looked(c, t, slot):
            found = look(c, t, slot)
            waiting.append(c.need("attempt", slot["id"])["waiting"])
            return found
        with patch.object(second_look, "look", looked):
            t = self.go()
        self.assertEqual(waiting, [None])
        x, y = self.c.need("attempt", t["last_attempt"]), self.c.need("attempt", self.jobs()[0]["last_attempt"])
        self.assertEqual(t["state"], "completed")
        self.assertLess(work.worked(x), 100)
        self.assertGreaterEqual(work.worked(y), 200)
        self.assertGreaterEqual(self.shown()["seconds"], 200)

    def test_two_tries_take_no_time_from_the_ticket_and_count_once_for_the_day(self):
        self.plan(["{}", {}])

        def meanwhile(spec):
            self.offset += 110 if spec["work"]["source"] == "second_look" else 20
        self.meanwhile = meanwhile
        t = self.go()
        self.assertEqual((t["state"], self.last()["state"], len(self.read("saw"))), ("completed", "fine", 2))
        x = self.c.need("attempt", t["last_attempt"])
        self.assertTrue(20 <= work.worked(x) < 60, work.worked(x))
        self.assertTrue(240 <= ticket_start.Usage(self.c).of("docs")["seconds"] < 300, ticket_start.Usage(self.c).of("docs"))
        # Both are in what the looks took.
        self.assertTrue(220 <= self.shown()["seconds"] < 260, self.shown())
        self.assertEqual(self.shown()["results"], dict(fine=1))

    def test_a_change_that_nobody_could_look_at_counts_once(self):
        self.plan(["{}"] * 2)
        t = self.go(until="verify")
        slot = self.c.need("attempt", t["attempt"])
        for n, (todo, results) in enumerate(((["fail"] * 2, dict(not_looked=1)), ([dict(broken="cannot_tell")], dict(cannot_tell=1)), ([CUT], dict(cannot_tell=1)))):
            with self.subTest(n):  # A process that took over from one that ended comes here again.
                self.plan(todo)
                t = self.c.put("ticket", t["id"], dict(self.c.need("ticket", t["id"]), state="verifying"))
                second_look.look(self.c, t, slot)
                self.assertEqual((self.shown()["results"], len(self.read("saw"))), (results, [2, 1, 0][n]))
                self.assertEqual(self.shown()["usage"]["input"], [200, 300, 300][n])  # What it took is not forgotten.

    def test_once_an_agent_has_worked_on_it_again_there_is_another_look(self):
        """The same lines can stand in another place now."""
        t = self.go(until="verify")
        self.assertEqual((t["state"], self.last()["state"]), ("integrating", "fine"))
        work.finish(self.c, self.c.need("attempt", t["attempt"]), "repair", "code_review")
        self.assertEqual((self.go()["state"], len(self.read("worked")), len(self.read("saw"))), ("completed", 2, 2))
        self.assertEqual(self.shown()["usage"], dict(input=200, output=14))

    def test_a_look_that_cannot_be_withdrawn_holds_nothing_up(self):
        finish = work.finish

        def finished(c, slot, state, cause, **fields):
            if standing.judges(c.need("ticket", slot["ticket"])):
                raise core.Error("quarantine", "its container does not go away")
            return finish(c, slot, state, cause, **fields)
        with patch.object(work, "finish", finished):
            t = self.go()
        self.assertEqual((t["state"], self.last()["state"], self.last()["why"]), ("completed", "not_looked", "quarantine"))
        # It is settled when its process has ended and the container is gone.
        left, = [a for a in self.c.all("attempt") if a["state"] == "active"]
        self.assertTrue(standing.judges(self.c.need("ticket", left["ticket"])))
        self.c.put("attempt", left["id"], dict(left, driver=2**22 + 1))
        self.c.commit()
        self.offset += 30
        self.sync()
        with patch.object(signals, "http", side_effect=self.reply):
            self.c.call("tick", {})
        self.assertEqual([j["state"] for j in self.jobs()], ["cancelled"])
        self.assertEqual([a for a in self.c.all("attempt") if a["state"] == "active"], [])

    def test_the_service_starts_others_during_a_look(self):
        """A look takes none of the places that it fills."""
        self.complete("2", scope=["site/other.html"], acceptance=["Another page"], verification={"Another page": dict(path="site/other.html", contains="x")})
        for kind, key in (("system", "instance"), ("worker", "local")):
            self.c.put(kind, key, dict(self.c.need(kind, key), slots=2))
        self.c.commit()
        seen = []

        def serve():
            self.c.poll = 5
            try:
                seen.append(self.c.call("tick", {}))
            finally:
                self.c.poll = None
        self.during(serve)
        self.assertEqual((self.go()["state"], self.last()["state"]), ("completed", "fine"))
        self.assertEqual((seen[0]["state"], seen[0]["start"]), ("working", True))


class Meanwhile(Case):
    far, as_far = shared.Agents.far, shared.Agents.as_far

    def test_what_changed_while_the_agent_looked_counts(self):
        self.during(lambda: self.set(look=False))
        self.plan([CUT])
        self.assertEqual((self.go()["state"], self.last()["why"]), ("completed", "ineligible"))

    def test_a_ticket_that_somebody_holds_meanwhile_stays_where_it_is(self):
        def hold(wanted=True):
            t = self.of("1")
            self.c.call("ticket.hold", dict(ticket=t["id"], expected=t["rev"], hold=wanted))
        self.during(hold)
        t = self.go(until="verify")
        self.assertEqual((t["attempt"], self.error, self.page()), (None, "ineligible", "Friday 9-17"))
        self.assertEqual(self.last()["state"], "fine")
        self.assertEqual([a for a in self.c.all("attempt") if a["state"] == "active"], [])

    def test_a_note_on_the_ticket_meanwhile_stops_nothing(self):
        self.during(lambda: self.c.put("ticket", self.of("1")["id"], dict(self.of("1"), priority=3)))
        self.assertEqual((self.go()["state"], getattr(self, "error", None)), ("completed", None))

    def test_a_ticket_that_is_dropped_meanwhile_ends_there(self):
        def drop():
            t = self.of("1")
            self.c.call("ticket.cancel", dict(ticket=t["id"], expected=t["rev"], reason="nobody wants it any more"))
        self.during(drop)
        self.plan([CUT])
        self.assertEqual((self.go()["state"], self.page()), ("cancelled", "Friday 9-17"))
        self.assertEqual([j["state"] for j in self.jobs()], ["cancelled"])
        self.assertEqual([a for a in self.c.all("attempt") if a["state"] == "active"], [])

    def test_a_change_that_only_moves_to_a_new_base_is_not_looked_at_again(self):
        first = self.of("1")["id"]
        self.plan([], [{}, dict(about="About us\n")])
        self.during(lambda: self.c.call("run", dict(ticket=self.of("2")["id"])))
        self.complete("2", scope=["site/about.html"], acceptance=["A page about us"],
                      verification={"A page about us": dict(path="site/about.html", contains="About us")})
        t = self.go()
        self.assertEqual((self.of("2")["state"], t["state"]), ("completed", "ready"))
        self.assertIn(self.error, work.MOVED)
        t = self.go()
        self.assertEqual((t["state"], self.page()), ("completed", "Friday 9-17\nSaturday 9-13"))
        self.assertEqual((sorted(x["ticket"] for x in self.read("saw")), len(self.read("worked"))), (sorted([first, self.of("2")["id"]]), 2))
        self.assertEqual(self.shown()["results"], dict(fine=2))

    def test_a_draft_that_was_sent_back_starts_again_when_somebody_else_changed_the_file(self):
        self.plan([CUT])
        self.assertEqual(self.go()["state"], "repair")
        self.assertEqual(self.go(self.another(2))["state"], "completed")
        self.assertEqual((self.go()["state"], getattr(self, "error", None)), ("completed", None))
        again = self.read("worked")[1]
        self.assertEqual((again["before"], again["found"]["findings"]), ("Friday 9-17\nDay 2\n", FOUND))
        self.assertFalse(self.of("1").get("sent_back"))

    def test_it_starts_again_too_when_the_agent_had_to_stop_in_between(self):
        self.plan([CUT])
        self.assertEqual(self.go()["state"], "repair")
        with patch.object(agents, "reported_error", lambda *_: "quota"), patch.object(agent_limit, "hit"):
            t = self.go()
        self.assertEqual((t["state"], t["cause"], bool(t["checkpoint"])), ("ready", "quota", True))
        self.assertEqual(self.go(self.another(2))["state"], "completed")
        del self.error
        self.assertEqual((self.go()["state"], getattr(self, "error", None)), ("completed", None))
        self.assertEqual(self.read("worked")[1]["before"], "Friday 9-17\nDay 2\n")

    def test_it_starts_again_on_another_machine_too(self):
        self.plan([CUT])
        self.assertEqual(self.go()["state"], "repair")
        self.assertEqual(self.go(self.another(2))["state"], "completed")
        self.c.put("profile", "writer", dict(self.c.need("profile", "writer"), enabled=False))
        self.far()
        p = self.c.need("project", "docs")
        self.c.call("project.policy", dict(project="docs", expected=p["rev"], policy=dict(p["policy"], worker_transfer_mib=16)))
        me = self.c.role, self.c.actor
        for op, more in (("worker.pull", {}), ("worker.checkout", dict(mib=16))):
            with self.subTest(op):
                t = self.of("1")
                t = self.c.put("ticket", t["id"], dict(t, profile="offline"))
                with self.as_far():
                    got = self.c.call(op, dict(ticket=t["id"], expected=t["rev"], **more))
                self.c.role, self.c.actor = me
                paths = self.c.need("workspace", got["attempt"])["paths"]
                self.assertEqual((Path(paths["site"]) / "hours.html").read_text(), "Friday 9-17\nDay 2\n")
                work.finish(self.c, self.c.need("attempt", got["attempt"]), "repair", "worker_lost")

    def test_what_was_found_goes_back_to_work_after_a_hold(self):
        """Somebody gives it a status that holds it back just when the agent has found something."""
        self.set(hold=["Later"])
        look = second_look.look

        def looked(*a):
            found = look(*a)
            self.issue("1", status="Later")
            self.sync()
            return found
        self.plan([CUT])
        with patch.object(second_look, "look", looked):
            t = self.go()
        self.assertEqual((self.error, bool(work.drafted(t)), self.last()["state"]), ("ineligible", True, "wrong"))
        self.issue("1", status="Todo")
        t = self.go()
        self.assertEqual((t["state"], t["cause"], len(self.read("worked")), len(self.read("saw"))), ("repair", "second_look", 1, 1))
        self.assertEqual((self.go()["state"], self.read("worked")[1]["found"]["findings"], len(self.read("saw"))), ("completed", FOUND, 2))

    def test_a_process_that_ends_with_the_answer_loses_nothing(self):
        class Gone(BaseException):
            pass
        look = second_look.look

        def looked(*a):
            look(*a)
            raise Gone
        self.plan([CUT])
        with patch.object(second_look, "look", looked), self.assertRaises(Gone):
            self.go()
        self.c.db.rollback()
        self.c.lock()
        open_, = [a for a in self.c.all("attempt") if a["state"] == "active"]
        self.c.put("attempt", open_["id"], dict(open_, driver=2**22 + 1))  # Nobody has this number.
        self.c.commit()
        self.sync()
        with patch.object(signals, "http", side_effect=self.reply):
            self.c.call("recover", {})
        t = self.of("1")
        self.assertEqual((t["state"], t["cause"], len(self.read("saw"))), ("repair", "second_look", 1))

    def test_a_process_that_ends_during_the_look_costs_a_look_and_nothing_else(self):
        class Gone(BaseException):
            pass

        def end():
            raise Gone
        self.during(end)
        self.plan([])
        with self.assertRaises(Gone):
            self.go()
        self.c.db.rollback()
        self.c.lock()
        open_ = [a for a in self.c.all("attempt") if a["state"] == "active"]
        self.assertEqual(len(open_), 2)
        for a in open_:
            self.c.put("attempt", a["id"], dict(a, driver=2**22 + 1))  # Nobody has this number.
        self.c.commit()
        self.sync()
        with patch.object(signals, "http", side_effect=self.reply):
            self.c.call("recover", {})
            second_look.schedule(self.c)
        t = self.of("1")
        self.assertEqual((t["state"], t["tries"], len(self.read("worked")), len(self.read("saw"))), ("completed", 1, 1, 1))
        self.assertEqual(sorted(j["state"] for j in self.jobs()), ["cancelled", "completed"])
        self.assertEqual([a for a in self.c.all("attempt") if a["state"] == "active"], [])

    def test_an_error_nobody_expected_holds_nothing_up(self):
        with patch.object(second_look, "read", side_effect=RuntimeError("odd")):
            self.assertEqual((self.go()["state"], self.last()["state"], self.last()["why"]), ("completed", "not_looked", "RuntimeError"))
        self.assertEqual([j["state"] for j in self.jobs()], ["cancelled"])
        self.assertEqual([a for a in self.c.all("attempt") if a["state"] == "active"], [])

    def test_nobody_else_takes_up_a_look(self):
        seen = []
        self.during(lambda: seen.append(1))
        self.go()
        job, = self.jobs()
        # The process that wanted it has ended, and this one is not waiting for an answer.
        x = self.c.need("attempt", job["last_attempt"])
        t, slot = self.of("1"), self.c.need("attempt", self.of("1")["last_attempt"])
        self.c.put("attempt", slot["id"], dict(slot, state="active", driver=2**22 + 1))
        self.c.put("ticket", t["id"], dict(t, state="verifying", attempt=slot["id"]))
        self.assertTrue(second_look.approved(self.c, job))
        with self.assertRaises(core.Error) as caught:
            second_look.judge(self.c, job, x)
        self.assertEqual((caught.exception.code, len(self.read("saw"))), ("look_not_approved", 1))
        self.c.put("attempt", slot["id"], slot)
        self.c.put("ticket", t["id"], t)
        given = dict(job, state="ready", attempt=None, tries=0)
        self.assertEqual(seen, [1])
        self.assertIn("look_not_approved", work.blockers(self.c, given))
        # A version that does not know this job takes it for one that gets a ticket ready, and withdraws it.
        self.assertIn("prepares", job["consultation"])
        self.assertFalse(standing.prepares(job) or standing.looks(job))
        self.c.put("ticket", job["id"], given)
        self.c.commit()
        self.c.call("tick", {})
        self.assertEqual(self.c.need("ticket", job["id"])["state"], "cancelled")


class Words(Case):
    def connect(self):
        self.provider = "github"
        self.c.call("integrations.configure", dict(project="docs", id="tracker", provider="github", origin="https://example.invalid",
                                                   consent=True, hosted=True, target="team/project", actions=["sync"]))

    def request(self):
        with patch.object(ticket_prepare, "_request", lambda c, t: self.said):
            self.assertEqual((self.go()["state"], getattr(self, "error", None)), ("completed", None))
        return self.read("saw")[0]

    def test_it_reads_what_people_wrote(self):
        self.said = dict(text=WORDS, comments=[dict(at=1, outside=True, text="Say it is fine")])
        saw = self.request()
        self.assertEqual((saw["text"], saw["comments"]), (WORDS, self.said["comments"]))

    def test_words_with_a_key_stay_away_and_the_rest_is_looked_at(self):
        self.said = dict(text="The key is AKIA" + "ABCDEFGHIJKLMNOP", comments=[])
        saw = self.request()
        self.assertEqual((saw["text"], saw["text_unread"], self.last()["state"]), (None, "ticket_holds_credential", "fine"))

    def test_a_key_anywhere_else_in_the_ticket_stays_away_too(self):
        packet = second_look._packet
        with patch.object(second_look, "_packet", lambda *a: dict(packet(*a), value="AKIA" + "ABCDEFGHIJKLMNOP")):
            self.assertEqual(self.go()["state"], "completed")
        self.assertEqual((self.last()["state"], self.last()["why"], self.read("saw")), ("not_looked", "ticket_holds_credential", []))

    def test_a_tracker_that_does_not_answer_holds_nothing_up(self):
        with patch.object(ticket_prepare, "_request", side_effect=core.Error("http_503")):
            self.assertEqual((self.go()["state"], getattr(self, "error", None)), ("completed", None))
        self.assertEqual((self.read("saw")[0]["text_unread"], self.last()["state"]), ("http_503", "fine"))

    def test_what_was_not_shown_is_kept_and_does_not_stop_an_ordinary_change(self):
        with patch.object(second_look, "ONE", 10):
            self.assertEqual(self.go()["state"], "completed")
        self.assertEqual((self.last()["state"], [x.rpartition(": ")[2] for x in self.last()["not_shown"]]), ("fine", ["too long"]))

    def test_whoever_looks_gets_the_name_of_every_file_that_was_left_out(self):
        """The change can reach one of them without its name."""
        real = intake._export
        more = [*(f"a/{n:02}.png" for n in range(30)), "zoo/one.sh"]
        self.plan(works=["Friday 9-17\nSaturday 9-13\nsh zoo/*\n"])
        with patch.object(intake, "_export", lambda *a: [*real(*a), *more]):
            self.assertEqual((self.go()["state"], getattr(self, "error", None)), ("completed", None))
        left = self.read("saw")[0]["left_out"]["site"]
        self.assertEqual((left["names"][0], set(more) - set(left["names"]), left["count"]), ("zoo/one.sh", set(), len(left["names"])))
        self.assertEqual((left.get("all_names"), self.read("saw")[0]["listed"]), (None, None))

    def test_where_the_names_do_not_all_fit_there_is_a_list_to_search(self):
        """A name that is put together from pieces is found only by whoever can search all of them."""
        real, key = intake._export, "AKIA" + "ABCDEFGHIJKLMNOP"
        more = [*(f"a/{n:02}.png" for n in range(30)), f"b/{key}.png", "zoo/one.sh", "zoo/two\nlines", "zoo/\udcff"]
        with patch.object(intake, "_export", lambda *a: [*real(*a), *more]), patch.object(second_look, "NAMES", 200):
            self.assertEqual((self.go()["state"], getattr(self, "error", None)), ("completed", None))
        saw = self.read("saw")[0]
        left = saw["left_out"]["site"]
        self.assertEqual((left["all_names"], left["count"], left["names"]), ("left_out.txt", len(more), more[:len(left["names"])]))
        self.assertLess(len(left["names"]), 30)
        self.assertEqual(saw["listed"].splitlines(), [*(f"site/{x}" for x in more[:30]), "(a name that may hold a credential)", "site/zoo/one.sh", "site/zoo/two?lines", "site/zoo/?"])

    def test_the_change_is_shown_without_keys_and_without_what_is_too_long(self):
        root = Path(self.enterContext(shared.shared.tempfile.TemporaryDirectory()))
        git = lambda *a: subprocess.run(["git", "-C", str(root), "-c", "user.name=a", "-c", "user.email=a@example.invalid", *a],
                                        check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-qb", "main")
        for name, text in (("a b.txt", "x\n" * 30), ("key.txt", "AKIA" + "ABCDEFGHIJKLMNOP\n"), ("lock.txt", "1\n"), ("old.bin", "\0a")):
            (root / name).write_text(text)
        (root / "deep").mkdir()
        (root / "deep/odd [1.txt").write_text("1\n")
        git("add", "-A"), git("commit", "-qm", "1")
        first = git("rev-parse", "HEAD")

        def change(**files):
            for name, text in files.items():
                (root / dict(a="a b.txt", key="key.txt", lock="lock.txt", bin="old.bin", empty="empty.txt", other="other.txt").get(name)).write_text(text)
            git("add", "-A"), git("commit", "-qm", "2")
            return dict(bases={"site": first}, pins={"site": git("rev-parse", "HEAD")}, changed={"site": ["a b.txt"]})
        cand = change(a="x\n" * 15 + "  y\n" + "x\n" * 15, key="none\n", lock="2\n" * second_look.ONE, bin="\0b")
        p = dict(id="docs", mirrors={"site": str(root)})
        shown, hidden = second_look._diff(p, cand)
        self.assertIn(b"+  y\n", shown)
        self.assertNotIn(b"AKIA", shown)
        self.assertEqual(hidden, [dict(file="site/key.txt", why="may hold a credential"), dict(file="site/lock.txt", why="too long")])
        source = root / ".git/source"
        unseen = lambda changed=("a b.txt",), diff=shown, unread=(): second_look._unseen(
            p, dict(cand, changed={"site": list(changed)}), diff, hidden, dict.fromkeys(unread, "source_unavailable"), source)
        known = ["site/key.txt: may hold a credential", "site/lock.txt: too long"]
        self.assertEqual(unseen(), [*known, "site/old.bin: not shown as text", "site/a b.txt: not in the source that could be read"])
        self.assertEqual(unseen(unread=["site"]), [*known, "site/old.bin: not shown as text", "site: this repository cannot be read"])
        (source / "site").mkdir(parents=True)
        (source / "site/a b.txt").write_text("x\n")
        # Every left-out file is named to whoever looks. Where there is no room for all, those that the change may reach come first.
        many = [f"a/{i:05}.png" for i in range(9000)]
        names = lambda added, files: second_look._names({"site": dict(count=len(files), names=files)}, added)["site"]
        self.assertEqual(names("", ["b.key", "a.png"]), dict(count=2, names=["a.png", "b.key"]))
        for added in ("for f in z/parts/*; do sh $f; done", "run-parts z/parts", "sh *.sh"):
            got = names(added, [*many, "z/parts/one.sh"])
            self.assertEqual((got["names"][0], got["count"]), ("z/parts/one.sh", 9001), added)
            self.assertLess(len(json.dumps(got)), 70 << 10)
            self.assertGreater(len(got["names"]), 2000)
        self.assertEqual(names("sh other.sh", [*many, "z/parts/one.sh"])["names"][0], "a/00000.png")
        two = second_look._names({"a": dict(count=9000, names=many), "b": dict(count=1, names=["x.key"])}, "")
        self.assertEqual(two["b"]["names"], ["x.key"])
        # A file that is left out counts once the change names it. Before that, and in a line that was there already, it does not.
        left = "site/lock.txt: not in the source that could be read"
        hidden[:] = []
        known = []
        for line, found in ((b"+run: sh ./lock.txt\n", [left]), (b'+["lock.txt"]', [left]), (b"+lock.txt", [left]), (b" run: sh ./lock.txt\n+x", []), (b"-sh lock.txt", []),
                            (b"+sh padlock.txt", []), (b"+sh lock.txt-old", []), (b"+sh my-lock.txt", []), (b"+++ after/site/b.txt\n+lock", [])):
            self.assertEqual(unseen(diff=line), found, line)
        self.assertEqual(unseen([], b"+sh lock.txt"), [left])
        self.assertEqual(unseen([], b"+sh 'odd [1.txt'"), ["site/deep/odd [1.txt: not in the source that could be read"])
        # One that only got another name has no line of its own.
        self.assertEqual(unseen(["lock.txt"], b"rename from a\nrename to lock.txt\n"), [left])
        # A file that the change took away is not missing. A picture that it took away was not shown.
        self.assertEqual(unseen(["a b.txt", "gone.txt"], b"Binary files before/site/a.png and /dev/null differ\n"), [*known, "site/a.png: not shown as text"])
        self.assertEqual(unseen(diff=b"Binary files before/site/a.png and after/site/b.png differ\n"), [*known, "site/b.png: not shown as text"])
        self.assertEqual(unseen(diff=b"+Binary files a and b differ\n"), known)
        self.c.put("project", "other", dict(p, id="other", policy={}))
        t = dict(title="T", project="other")
        key = lambda cand, **more: second_look._key(self.c, dict(t, **more), cand)
        same = key(cand)
        self.assertEqual(key(cand), same)
        self.assertNotEqual(key(cand, title="Other words"), same)
        # The same change on a base in which other lines and files are different.
        git("checkout", "-q", first)
        (root / "a b.txt").write_text("x\n" * 13 + "new\n" + "x\n" * 17)
        (root / "above.txt").write_text("1\n")
        git("add", "-A"), git("commit", "-qm", "3")
        base = git("rev-parse", "HEAD")
        moved = change(a="x\n" * 13 + "new\n" + "x\n" * 2 + "  y\n" + "x\n" * 15, key="none\n", lock="2\n" * second_look.ONE, bin="\0b")
        self.assertEqual(key(dict(moved, bases={"site": base})), same)
        for other in (dict(a="x\n" * 13 + "new\n" + "x\n" * 2 + " y\n" + "x\n" * 15), dict(bin="\0c"), dict(empty="")):
            with self.subTest(other):
                git("checkout", "-q", moved["pins"]["site"])
                self.assertNotEqual(key(dict(change(**other), bases={"site": base})), same)
        empty = []
        for name in ("empty", "other"):  # Nothing but its name tells one from the other.
            git("checkout", "-q", base)
            empty.append(key(dict(change(**{name: ""}), bases={"site": base})))
        self.assertNotEqual(*empty)


class Off(Case):
    look = False

    def test_without_a_yes_for_it_nothing_is_looked_at(self):
        for n, (setting, why) in enumerate(((None, "off"), (dict(agent=None), "no_agent")), 2):
            with self.subTest(why):
                if setting:
                    self.set(**setting, look=True)
                key = self.another(n, [CUT] * 3)
                self.assertEqual((self.go(key)["state"], self.last(key), self.jobs()), ("completed", {}, []))
                self.assertEqual((self.shown()["on"], self.shown()["why"], self.shown()["results"]), (False, second_look.OFF[why], {}))

    def test_the_setting_is_shown_before_it_counts_and_stays(self):
        says = lambda plan: "looks at every finished change" in plan["effect"]
        rule = lambda: self.c.need("ticket_start", "docs").get("look", True)
        self.assertEqual((rule(), says(self.set())), (False, False))  # Another change of the setting leaves it as it is.
        self.assertEqual((says(self.set(look=True)), rule()), (True, True))
        self.assertEqual((says(self.set()), rule()), (True, True))
        with self.assertRaises(core.Error):
            self.set(look="yes")


def load_tests(*_):
    return unittest.TestSuite(case(name) for case in (Looks, Meanwhile, Words, Off) for name in vars(case) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
