"""The factory makes a project's checks faster by itself, from the offer to the measured result. Agents run without their container."""
import json
import sys
import unittest
from unittest.mock import patch

from test_control import git
import test_second_look as looked
import test_ticket_agent as shared
from test_ticket_agent import agents, core, signals, work

sys.path.insert(0, str(shared.Path(__file__).resolve().parents[1] / "engine"))
try:
    import check_history
    import delivery
    import faster_checks
    import guardrail_answers as answers
    import guardrail_look
    import publication
    import second_look
    import ticket_prepare
    import ticket_voice
finally:
    sys.path.pop(0)

DAY = 86400
CI = ".github/workflows/ci.yml"
OLD = "jobs:\n  build: {}\n  lint: {needs: build}\n  test: {needs: build}\n"
NEW = OLD.replace("lint: {needs: build}", "lint: {}")
DONE = "Lint starts at once"

# One program for all three jobs. Each start takes the next thing to do from a file, and leaves there what it was given.
AGENT = """import json, pathlib, sys
told, file = json.load(sys.stdin), pathlib.Path(sys.argv[1])
book = json.loads(file.read_text())
kind = {"second_look": "looks", "ticket.prepare": "fills"}.get(told["work"]["source"], "works")
do = book[kind].pop(0) if book[kind] else {}
if kind == "works":
    book["worked"].append(told)
    pathlib.Path("site/.github/workflows/ci.yml").write_text(do or book["new"])
else:
    root = next(pathlib.Path().glob("look-*" if kind == "looks" else "prepare"))
    given = json.loads((root / "ticket.json").read_text())
    book["saw"].append(given)
    usual = dict(asked="fine", broken="fine", extra="fine", findings=[]) if kind == "looks" else dict(fill=book["fill"])
    if "changed_files" in given:
        usual["files"] = {name: "checks" for name in given["changed_files"]}
    if do != "fail":
        (root / "report.json").write_text(json.dumps({"ticket": given["ticket"], **usual, **do}))
file.write_text(json.dumps(book))
print(json.dumps(dict(outcome="edited", usage=dict(input_tokens=100, output_tokens=7))))"""


def offer(key="lint", **fields):
    return {**dict(id=key, title=f"Do not let {key} wait", tradeoffs=f"None for {key}.", spending="none", effect="same"), **fields}


class Case(looked.Case):
    def setUp(self):
        real = shared.repo

        def repo(root, files):
            real(root, files)
            (root / CI).parent.mkdir(parents=True)
            (root / CI).write_text(OLD)
            git(root, "add", ".")
            git(root, "commit", "-qm", "Add the pipeline")

        self.enterContext(patch.object(shared, "repo", repo))
        super().setUp()
        for t in self.c.all("ticket"):  # Nothing else to do.
            self.c.put("ticket", t["id"], dict(t, state="cancelled"))
        self.history(30, 10, None, 10)  # It was worse once, and in one week too little came to say.
        self.answer()

    def agent(self, key="writer", **fields):
        return super().agent(key, **{"expires": core.now() + 400 * DAY, **fields})

    def setting(self):
        plan = super().setting()
        return dict(plan, agent=dict(plan["agent"], until=core.now() + 300 * DAY))

    def contain(self):
        self.book = self.c.home / "book.json"
        self.enterContext(patch.object(agents, "native", lambda *_: ([sys.executable, "-ISc", AGENT, str(self.book)], None)))
        self.enterContext(patch.object(agents.checks, "private_docker", lambda: ""))

    def plan(self, looks=(), works=(), fills=()):
        self.book.write_text(json.dumps(dict(looks=list(looks), works=list(works), fills=list(fills), saw=[], worked=[], new=NEW,
                                             fill=self.fill("lint: {}"))))

    @staticmethod
    def fill(contains, scope=CI):
        return dict(scope=["site/" + scope], acceptance=[DONE], verification={DONE: dict(path="site/" + scope, contains=contains)})

    def history(self, *waits, merged=20, state="read", machine=(), private=True):
        """What a read today says: how long changes waited in each of the last weeks, the newest last."""
        at = core.now()
        waits = [*[waits[0]] * (8 - len(waits)), *waits]
        rows = [dict(start=check_history._day(at - (8 - n) * 7 * DAY), merged=merged, read=5, wait_minutes=w) for n, w in enumerate(waits)]
        for week, minutes in zip(rows[len(rows) - len(machine):], machine):
            week["machine_minutes"] = minutes
        row = dict(weeks=rows, noticed=[], enough=True, private=private) if state == "read" else dict(reason="no_access")
        self.c.put("check_history", "docs", dict(project="docs", tried=at, repositories=dict(site=dict(row, state=state, at=at))))

    def answer(self, *options, question="shipping.keeps-up", state="partial", **fields):
        """What the examining agent says about the checks."""
        self.offset += 5
        prior = self.c.get("guardrail_answer", answers.key("docs", question), {})
        return self.c.call("guardrail.assess", dict(
            project="docs", question=question, state=state, why="Each change waits ten minutes", expected=prior.get("rev", 0),
            evidence=[dict(kind="run", ref="https://ci.example.com/runs/7", at=core.now() - 60, until=core.now() + 90 * DAY, caught="nothing")],
            **(dict(options=list(options or [offer()])) if state != "covered" else {}), **fields))

    def turn(self, later=3601):
        """The service comes by once."""
        self.offset += later
        faster_checks.schedule(self.c)
        self.c.commit()
        return self.picks()

    def picks(self):
        return self.c.get("faster_checks", "docs", {}).get("picks", [])

    def ticket(self, n=-1):
        return self.c.need("ticket", self.picks()[n]["ticket"])

    def work(self, n=-1):
        """Get it ready, then do it. That is what the service starts, in this order."""
        self.sync()
        ticket_prepare.schedule(self.c)
        for t in [t for t in self.c.all("ticket") if t.get("kind") == "prepare" and t["state"] not in ("completed", "cancelled")]:
            self.c.call("run", dict(ticket=t["id"]))
        self.offset += 5
        return self.run_it(n)

    def run_it(self, n=-1):
        self.error = None
        self.sync()
        try:
            self.c.call("run", dict(ticket=self.ticket(n)["id"]))
        except core.Error as e:
            self.c.lock()
            self.error = e.code
        return self.ticket(n)

    def refused(self, why, report):
        """Saying it better would not help. So the agent that gets it ready has no second try."""
        self.plan(fills=[report] * 2)
        with self.assertRaises(core.Error) as e:
            self.work()
        self.assertEqual(e.exception.code, why)
        self.c.lock()
        ticket_prepare.schedule(self.c)
        self.assertEqual(len(self.read("saw")), 1)

    def level(self, tier):
        ask = dict(project="docs", expected=self.c.call("assurance.plan", dict(project="docs"))["revision"], settings=dict(tier=tier))
        self.c.call("assurance.configure", dict(ask, approve=self.c.call("assurance.configure", ask)["approve"]))

    def main(self):
        return delivery.git(self.c.need("project", "docs")["mirrors"]["site"], "show", "main:" + CI) + "\n"

    def shown(self):
        return self.c.call("start.show", dict(project="docs"))["faster_checks"]


class Picks(Case):
    def test_from_the_offer_to_the_measured_result_without_a_person(self):
        pick, = self.turn()
        t = self.ticket()
        self.assertEqual((t["title"], t["source"], t["keeps_checks"], t["authorized"], t["acceptance"]),
                         ("Do not let lint wait", "guardrail.choose", "picked", False, []))
        for words in ("Each test still notices every mistake", "keeps running there, as often as now", "None for lint."):
            self.assertIn(words, t["instructions"])
        self.assertNotIn("hand the finished change to a person", t["instructions"])
        self.assertEqual((pick["before"], self.shown()["picked"][0]["state"]), (dict(site=10), "open"))
        # There is one at a time, however often the service comes by.
        self.assertEqual(len(self.turn()), 1)

        self.assertEqual((self.work()["state"], self.error, self.main()), ("completed", None, NEW))
        self.assertEqual(len(self.read("saw")), 2, "Once to get it ready, and once to look at it.")
        self.assertIn("keeps running there, as often as now", self.read("saw")[1]["text"])
        pick, = self.turn()
        self.assertEqual((pick["repositories"], self.shown()["picked"][0]["state"]), (["site"], "landed"))

        # The next examination reads the history anew. Until then there is nothing to compare.
        self.offset += 9 * DAY
        with patch.object(guardrail_look, "again") as again:
            self.turn()
            self.turn()
        again.assert_called_once_with(self.c, "docs", faster_checks.RESULTS)
        self.history(10, 10, 6)
        self.turn()
        self.assertEqual(self.c.all("question"), [])
        found, = self.shown()["picked"]
        self.assertEqual({k: found[k] for k in ("state", "before", "after", "saved_minutes_a_week", "worth_it")},
                         dict(state="measured", before=dict(site=10), after=dict(site=6), saved_minutes_a_week=80, worth_it=True))

        # The answer is from before the change. Only a new one leads to the next pick.
        self.answer(offer(), offer("browser"))
        self.c.put("guardrail_answer", answers.key("docs", "shipping.keeps-up"), dict(
            self.c.need("guardrail_answer", answers.key("docs", "shipping.keeps-up"))))
        self.assertEqual([x["title"] for x in self.turn()], ["Do not let lint wait", "Do not let browser wait"])

    def test_an_answer_from_before_the_change_leads_to_nothing(self):
        self.answer(offer(), offer("browser"))
        self.turn()
        self.assertEqual(self.work()["state"], "completed")
        self.turn()
        # Somebody examined the project again soon after that, but before the weeks that tell.
        self.answer(offer(), offer("browser"))
        self.offset += 9 * DAY
        self.history(10, 10, 6)
        self.assertEqual([x.get("end") for x in self.turn()], ["measured"])
        self.assertEqual(len(self.turn()), 1)
        self.answer(offer(), offer("browser"))
        self.assertEqual(len(self.turn()), 2)

    def test_only_what_costs_nothing_and_keeps_every_check(self):
        self.answer(offer("machines", spending="required"), offer("unclear", spending="unknown"), offer("nightly", effect="later"),
                    offer("fewer", effect="fewer"))
        self.assertEqual(self.turn(), [])
        self.assertEqual({(x["title"], x["why"]) for x in self.shown()["left_for_a_person"]}, {
            ("Do not let machines wait", "it costs money or does not say"), ("Do not let unclear wait", "it costs money or does not say"),
            ("Do not let nightly wait", "it would check less before a release"), ("Do not let fewer wait", "it would check less before a release")})
        self.answer(offer("machines", spending="required"), offer("browser"))
        self.assertEqual([x["title"] for x in self.shown()["left_for_a_person"]], ["Do not let machines wait"])
        self.assertEqual([x["title"] for x in self.turn()], ["Do not let browser wait"])
        # Once nothing is missing any more, nobody has to choose either.
        record = self.c.need("guardrail_answer", answers.key("docs", "shipping.keeps-up"))
        self.assertEqual(len(self.shown()["left_for_a_person"]), 1)
        self.c.put("guardrail_answer", record["id"], dict(record, state="covered"))
        self.assertEqual(self.shown()["left_for_a_person"], [])

    def test_a_project_whose_checks_are_fast_enough_gets_no_ticket(self):
        self.answer(state="covered")
        self.assertEqual(self.turn(), [])
        self.assertEqual(len([t for t in self.c.all("ticket") if t["source"] == "guardrail.choose"]), 0)

    def test_what_a_person_said_counts(self):
        self.c.call("guardrail.choose", dict(project="docs", question="shipping.keeps-up", option="none", respondent_kind="human",
                                             expected=self.c.need("guardrail_answer", answers.key("docs", "shipping.keeps-up"))["rev"]))
        self.assertEqual(self.turn(), [])

    def test_what_the_owner_picked_and_dropped_is_not_picked_again(self):
        self.answer(offer(), offer("browser"))
        self.c.call("guardrail.choose", dict(project="docs", question="shipping.keeps-up", option="lint", respondent_kind="human",
                                             expected=self.c.need("guardrail_answer", answers.key("docs", "shipping.keeps-up"))["rev"]))
        t, = [t for t in self.c.all("ticket") if t["source"] == "guardrail.choose"]
        self.assertEqual((t["keeps_checks"], len(t["acceptance"])), ("chosen", 5))
        self.assertIn("hand the finished change to a person", t["instructions"])
        self.assertEqual(self.turn(), [], "One of the owner's own is open.")
        work.transition(self.c, t, "cancelled", "no")
        self.assertEqual([x["title"] for x in self.turn()], ["Do not let browser wait"])

    def test_it_is_off_where_tickets_need_a_person(self):
        for setting, why in ((dict(tickets="chosen", ready=["ready"]), "chosen"), (dict(tickets="ask"), "ask"), (dict(look=False), "off"),
                             (dict(faster_checks=False), "faster_off"), (dict(agent=None), "no_agent")):
            with self.subTest(why=why):
                plan = self.set(**{"tickets": "everything", "look": True, "faster_checks": True, **self.setting(), **setting})
                self.assertNotIn("checks faster by itself", plan["effect"])
                self.assertEqual(self.turn(), [])
                self.assertEqual((self.shown()["on"], self.shown()["why"]), (False, faster_checks.WHY[why]))
        self.assertIn("checks faster by itself", self.set(look=True, faster_checks=True, **self.setting())["effect"])
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), paused=True))
        self.assertEqual(self.turn(), [])
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), paused=False))
        self.assertEqual(len(self.turn()), 1)
        with self.assertRaises(core.Error):
            self.set(faster_checks="yes")

    def test_the_service_does_it(self):
        self.offset += 5
        self.sync()
        with patch.object(signals, "http", side_effect=self.reply):
            self.c.call("tick", {})
        self.assertEqual([x["title"] for x in self.picks()], ["Do not let lint wait"])

    def test_it_comes_by_once_an_hour(self):
        self.answer(state="covered")
        self.turn()
        self.answer()
        self.assertEqual(self.turn(3000), [])
        self.assertEqual(len(self.turn(700)), 1)


    def test_an_earlier_yes_does_not_cover_it(self):
        """Whoever approved the setting before the factory could do this never agreed to it."""
        plain = self.setting()
        for why, lost in (("not_asked", ("faster_checks",)), ("not_asked", ("faster_checks", "look"))):
            rule = self.c.need("ticket_start", "docs")
            self.c.put("ticket_start", "docs", {k: v for k, v in rule.items() if k not in ("rev", *lost)})
            self.assertEqual(self.turn(), [])
            self.assertEqual((self.shown()["on"], self.shown()["why"]), (False, faster_checks.WHY[why]))
        # The next yes does, without naming it, and the preview has said so.
        self.assertIn("checks faster by itself", self.set(**plain)["effect"])
        self.assertEqual((self.shown()["on"], len(self.turn())), (True, 1))

    def test_a_level_that_wants_proof_leaves_the_pick_to_a_person(self):
        self.level("regulated")
        self.assertEqual((self.turn(), self.shown()["why"]), ([], faster_checks.WHY["regulated"]))
        # A yes given under that level said nothing about it. So it does not count once the level is looser.
        self.assertNotIn("checks faster by itself", self.set(**self.setting())["effect"])
        self.level("standard")
        self.assertEqual((self.turn(), self.shown()["why"]), ([], faster_checks.WHY["not_asked"]))
        self.set(**self.setting())
        self.assertEqual(len(self.turn()), 1)
        self.level("regulated")
        self.assertEqual([x["why"] for x in self.turn()], ["regulated"])
        # What cannot be read is no looser level.
        self.c.put("assurance", "docs", dict(self.c.need("assurance", "docs"), settings="?"))
        self.assertEqual(self.shown()["why"], faster_checks.WHY["regulated"])

    def test_there_is_one_at_a_time(self):
        """Also when another question has an offer of its own, which nothing else would hold back."""
        self.answer(offer(), offer("browser"))
        self.answer(offer("unit"), question="shipping.acted-on")
        for _ in range(3):
            self.assertEqual([x["title"] for x in self.turn()], ["Do not let lint wait"])
        self.assertEqual(len([t for t in self.c.all("ticket") if t.get("kind") == "guardrail"]), 1)
        work.transition(self.c, self.ticket(), "cancelled", "no")
        self.assertEqual([x["title"] for x in self.turn()], ["Do not let lint wait", "Do not let browser wait"])

    def test_one_that_somebody_closed_makes_room_for_the_next(self):
        self.answer(offer(), offer("browser"), offer("unit"))
        for n, op in enumerate(("ticket.cancel", "ticket.reject")):
            self.turn()
            t = self.ticket()
            self.c.call(op, dict(ticket=t["id"], expected=t["rev"], reason="Not now"))
            self.turn()
            self.assertEqual([x.get("end") for x in self.picks()], ["dropped"] * (n + 1) + [None])
            self.assertEqual(self.shown()["picked"][n]["state"], "dropped")
            self.assertTrue(self.shown()["picked"][n]["why"])

    def test_the_wait_before_is_the_middle_of_the_last_weeks(self):
        self.history(30, 10, 20)
        self.assertEqual(self.turn()[0]["before"], dict(site=15))


class Guards(Case):
    def test_what_was_not_shown_cannot_be_fine(self):
        """The other agent says that all is well, and has not seen all of the change."""
        real = guardrail_look.export

        def without(how):
            def export(p, pins, root, most=20):
                left = real(p, pins, root, most)
                if how == "file":
                    (root / "source/site" / CI).unlink()
                return (left[0], dict(site="source_unavailable")) if how == "repository" else left
            return patch.object(guardrail_look, "export", export)

        big = NEW + "# " + "x" * (second_look.ONE + 10) + "\n"
        self.answer(*(offer(str(n)) for n in range(4)))
        for n, (how, work_, told) in enumerate((
                (None, big, f"site/{CI}: too long"), (None, NEW + "# \0\n", f"site/{CI}: not shown as text"),
                ("file", NEW, f"site/{CI}: not in the source that could be read"), ("repository", NEW, "site: this repository cannot be read"))):
            with self.subTest(told=told), without(how):
                self.turn()
                self.plan(works=[work_, work_ + "#\n"])
                t = self.work()
                self.assertEqual((t["state"], t["cause"], self.main()), ("repair", "look_required", OLD), getattr(self, "error", None))
                seen = self.c.need("second_look", t["id"])["looks"][-1]
                self.assertEqual((seen["state"], seen["answers"]["asked"], seen["not_shown"]), ("cannot_tell", "cannot_tell", [told]))
                self.assertEqual(self.c.call("explain", dict(ticket=t["id"]))["second_look"]["not_shown"], [told])
                self.run_it()
                note = self.read("worked")[1]["untrusted_second_look"]
                self.assertEqual(note["not_clear"], ["asked"])
                self.assertIn(told, note["findings"][0]["what"])
                self.assertLessEqual(len(note["findings"][0]["what"]), 600)
                self.assertEqual((self.turn(60)[n].get("why"), self.main()), ("unclear", OLD))

    def test_a_script_that_nobody_can_read_may_not_take_over(self):
        """It is no part of the change, but it decides from now on what is checked."""
        real = guardrail_look.export

        def export(p, pins, root, most=20):
            left = real(p, pins, root, most)
            (root / "source/site/hours.html").unlink()
            return left
        self.turn()
        self.plan(works=[NEW.replace("test: {needs: build}", "test: {run: sh ./hours.html}"), NEW])
        with patch.object(guardrail_look, "export", export):
            self.assertEqual(self.work()["cause"], "look_required")
            self.assertEqual(self.c.need("second_look", self.ticket()["id"])["looks"][-1]["not_shown"], ["site/hours.html: not in the source that could be read"])
            # Nothing else in this project is held up because that file cannot be read.
            self.assertEqual((self.run_it()["state"], self.main()), ("completed", NEW))

    def test_a_file_in_a_repository_that_the_change_does_not_touch_counts_too(self):
        """The checks of one repository can run a script of another one."""
        self.turn()
        root = self.c.home / "tools"
        shared.repo(root, {"only-here.sh": "true\n"})
        asked = dict(project="docs", expected=self.c.need("project", "docs")["rev"], name="tools", path=str(root))
        self.c.call("project.extend", dict(asked, approve=self.c.call("project.extend", asked)["approve"]))
        real = guardrail_look.export

        def export(p, pins, root, most=20):
            left = real(p, pins, root, most)
            (root / "source/tools/only-here.sh").unlink()
            return left
        self.plan(works=[NEW.replace("test: {needs: build}", "test: {run: sh ../tools/only-here.sh}")])
        with patch.object(guardrail_look, "export", export):
            self.assertEqual(self.work()["cause"], "look_required")
        self.assertEqual(self.c.need("second_look", self.ticket()["id"])["looks"][-1]["not_shown"], ["tools/only-here.sh: not in the source that could be read"])

    def test_a_fault_stays_a_fault_when_something_was_not_shown(self):
        self.turn()
        gap = dict(question="broken", what="The tests are skipped now.")
        self.plan(looks=[dict(broken="wrong", findings=[gap])], works=[NEW + "# " + "x" * (second_look.ONE + 10) + "\n"])
        self.assertEqual(self.work()["cause"], "second_look")
        seen = self.c.need("second_look", self.ticket()["id"])["looks"][-1]
        self.assertEqual((seen["state"], seen["findings"], len(seen["not_shown"])), ("wrong", [gap], 1))

    def test_many_parts_that_were_not_shown_still_fit_into_one_finding(self):
        said = second_look._not_shown([f"site/{'deep/' * 60}{n}.txt: too long" for n in range(9)])
        self.assertLessEqual(len(said), 600)
        self.assertIn("0.txt: too long", said)
        self.assertIn("and 6 more", said)
        self.assertIn("see this: a: too long; b: too long. So", second_look._not_shown(["a: too long", "b: too long"]))

    def test_without_a_look_it_does_not_go_out(self):
        self.turn()
        self.plan(looks=["fail", "fail", dict(asked="cannot_tell")])
        for _ in range(2):
            t = self.work()
            self.assertEqual((t["state"], t["cause"], self.main()), ("repair", "look_required", OLD))
            self.assertTrue(t["checkpoint"] and t["sent_back"], "The next try goes on from what is there.")
            spent = self.c.put("ticket", t["id"], dict(t, tries=t["max_attempts"]))
            self.offset += 400
            self.assertEqual(ticket_voice._text(self.c, spent, [], []), (ticket_voice.UNSEEN, {}))
            self.c.put("ticket", t["id"], {k: v for k, v in t.items() if k != "rev"})
        self.assertEqual(self.run_it()["state"], "completed")
        self.assertEqual(self.main(), NEW)
        # Whoever worked on it again was told what could not be seen. Before that, nobody had looked.
        told = [x.get("untrusted_second_look") for x in self.read("worked")]
        self.assertEqual((told[:2], told[2]["not_clear"]), ([None, None], ["asked"]))

    def test_a_pick_that_touches_the_product_goes_back(self):
        """Nobody asked for it. So the product stays as it is, whatever else is fine."""
        self.turn()
        self.plan(looks=[dict(files={"site/" + CI: "product"}), dict(files={"site/" + CI: "cannot_tell"}), dict(files={}), {}])
        states = []
        for n in range(4):
            t = self.work() if not n else self.run_it()
            states.append((t["cause"], self.main() == OLD, second_look.last(self.c, t["id"])["answers"]["extra"]))
            self.offset += 400
        self.assertEqual(states, [("second_look", True, "wrong"), ("look_required", True, "cannot_tell"), ("look_required", True, "cannot_tell"),
                                  (t["cause"], False, "fine")])
        self.assertEqual(self.read("saw")[1]["changed_files"], ["site/" + CI])
        told = [x.get("untrusted_second_look") for x in self.read("worked")]
        self.assertIn("This changes the product and not only its checks: site/" + CI, told[1]["findings"][0]["what"])
        self.assertIn("could not tell whether this is part of the product", told[2]["findings"][0]["what"])

    def test_what_is_said_about_each_file_has_to_be_usable(self):
        fine = dict(ticket="T", asked="fine", broken="fine", extra="fine", findings=[])
        say = lambda files, **more: second_look.read(dict(id="T"), json.dumps(dict(fine, **more, **({} if files is None else dict(files=files)))), ["a", "b"])
        self.assertEqual(say(dict(a="checks", b="checks", other="product"))["state"], "fine", "Only the files of this change count.")
        for bad in (None, [], "checks", dict(a="tests", b="checks")):
            with self.subTest(files=bad), self.assertRaises(core.Error) as e:
                say(bad)
            self.assertEqual(e.exception.code, "invalid_report")
        with self.assertRaises(core.Error):
            second_look.read(dict(id="T"), json.dumps(dict(fine, files={})))  # Nobody asked about them.
        full = [dict(question="broken", what=str(n)) for n in range(second_look.FINDINGS)]
        both = say(dict(a="product", b="cannot_tell"), broken="wrong", findings=full)
        self.assertEqual((both["state"], len(both["findings"]), both["findings"][0]["question"]), ("wrong", second_look.FINDINGS, "extra"))
        self.assertEqual(say(dict(a="checks"), broken="wrong", findings=full)["findings"], full, "A fault says more than a doubt.")
        many = second_look.read(dict(id="T"), json.dumps(dict(fine, files={})), ["long/" * 40 + str(n) for n in range(9)])["findings"][0]["what"]
        self.assertTrue(len(many) <= 600 and "and 6 more" in many, len(many))

    def test_the_products_own_work_goes_first_but_not_for_ever(self):
        self.turn()
        t, now = self.ticket(), core.now()
        for age, first in ((0, False), (23, False), (25, True)):
            with self.subTest(age=age):
                old = dict(t, created=now - age * 3600)
                own = dict(t, id="OWN", priority=0, created=now)
                with patch.object(self.c, "all", lambda kind: [old, own] if kind == "ticket" else []):
                    self.assertEqual(work.order(self.c)[0]["id"] == t["id"], first)
        chosen = self.c.call("guardrail.choose", dict(project="docs", question="shipping.acted-on", option="lint", expected=self.answer(question="shipping.acted-on")["rev"]))
        self.assertEqual(self.c.need("ticket", chosen["choice"]["ticket"])["priority"], 0, "What the owner picked waits for nobody.")

    def test_what_nobody_can_tell_twice_is_given_up(self):
        """Whoever makes the change is told once what is missing. After that, more tries would only cost time."""
        self.answer(offer(), offer("browser"))
        self.turn()
        gap = dict(question="broken", what="The browser tests are not in the source.")
        self.plan(looks=[dict(broken="cannot_tell", findings=[gap])] * 9, works=[NEW + f"# {n}\n" for n in range(9)])
        self.work()
        self.assertEqual((self.ticket()["cause"], self.turn(60)[0].get("end")), ("look_required", None))
        self.run_it()
        told = self.read("worked")[1]["untrusted_second_look"]
        self.assertEqual((told["not_clear"], told["findings"]), (["broken"], [gap]))
        # It is decided at once, before an agent starts again. The next offer takes its place.
        self.assertEqual([(x.get("end"), x.get("why")) for x in self.turn(60)], [("dropped", "unclear"), (None, None)])
        self.assertEqual((self.ticket(0)["state"], self.main()), ("cancelled", OLD))

    def test_a_doubt_before_and_after_a_fault_is_not_twice_in_a_row(self):
        self.turn()
        doubt = dict(broken="cannot_tell")
        self.plan(looks=[doubt, dict(broken="wrong", findings=[dict(question="broken", what="The tests are skipped now.")]), doubt],
                  works=[NEW + f"# {n}\n" for n in range(9)])
        self.work()
        for _ in range(2):
            self.run_it()
            self.assertIsNone(self.turn(60)[0].get("end"))
        self.assertNotIn("findings", self.read("worked")[1]["untrusted_second_look"])

    def test_a_try_that_goes_on_is_left_alone(self):
        """It came back once and an agent has it again. So nobody comes by before the hour is over."""
        self.turn()
        self.plan(looks=[dict(broken="cannot_tell")])
        self.work()
        due = lambda: self.c.need("faster_checks", "docs")["due"]
        t, then = self.ticket(), due()
        self.assertEqual(t["state"], "repair")
        for mark in (dict(attempt="A"), dict(state="ready")):
            self.c.put("ticket", t["id"], dict(self.ticket(), **mark))
            self.turn(60)
            self.assertEqual(due(), then, mark)
            self.c.put("ticket", t["id"], dict(self.ticket(), attempt=None, state="repair"))
        self.turn(60)
        self.assertGreater(due(), then)
        # One that ended long ago does not keep anybody busy.
        row, then = self.c.need("faster_checks", "docs"), due()
        self.c.put("faster_checks", "docs", dict(row, picks=[dict(row["picks"][0], end="dropped", why="stuck")]))
        self.turn(60)
        self.assertEqual(due(), then)

    def test_what_may_cost_or_do_harm_needs_a_person_and_is_dropped(self):
        """Whoever gets the ticket ready sees more of the project than the offer says."""
        self.answer(offer(), offer("browser"))
        self.turn()
        self.assertIn("It must not cost more", self.ticket()["instructions"])
        self.plan(fills=[dict(fill=dict(self.fill("lint: {}"), risk="high"))])
        self.assertEqual((self.work()["risk"], self.error), ("high", "ineligible"))
        self.assertEqual([(x.get("end"), x.get("why")) for x in self.turn()], [("dropped", "needs_a_person"), (None, None)])
        self.assertEqual(self.c.all("question"), [])

    def test_what_checks_less_goes_back_and_then_is_given_up(self):
        self.turn()
        less = dict(broken="wrong", findings=[dict(question="broken", what="The tests are skipped now.")])
        self.plan(looks=[less] * 9, works=[NEW + f"# {n}\n" for n in range(9)])
        self.work()
        for _ in range(6):
            self.run_it()
        self.assertEqual((self.ticket()["cause"], work.counted(self.ticket()), self.error, self.main()), ("second_look", 4, "ineligible", OLD))
        pick, = self.turn()
        self.assertEqual((pick["end"], pick["why"], self.ticket()["state"]), ("dropped", "attempt_limit", "cancelled"))
        self.assertEqual(len(self.turn()), 1, "It is not picked again.")

    def test_an_owner_who_approves_the_ticket_decides(self):
        self.turn()
        self.plan(looks=["fail", "fail"])
        self.sync()
        ticket_prepare.schedule(self.c)
        job, = [t for t in self.c.all("ticket") if t.get("kind") == "prepare"]
        self.c.call("run", dict(ticket=job["id"]))
        t = self.ticket()
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(authorized=True, profile="writer")))
        self.assertEqual(self.run_it()["state"], "completed")

    def test_other_tickets_still_go_out_without_a_look(self):
        for keeps, set_, missing in ((None, {}, False), ("chosen", {}, True), ("chosen", dict(look=False), False), ("picked", dict(look=False), True)):
            with self.subTest(keeps=keeps, set=set_):
                self.set(**{"look": True, **self.setting(), **set_})
                self.assertEqual(second_look.missing(self.c, dict(id="T", project="docs", keeps_checks=keeps, authorized=False)), missing)

    def test_a_look_at_another_version_does_not_count(self):
        self.turn()
        self.assertEqual(self.work()["state"], "completed")
        t = self.ticket()
        self.assertFalse(second_look.missing(self.c, t))
        row = self.c.need("second_look", t["id"])
        self.c.put("second_look", t["id"], dict(row, looks=[dict(row["looks"][-1], key="other")]))
        self.assertTrue(second_look.missing(self.c, t))

    def test_nobody_is_asked_about_it(self):
        self.answer(offer(), offer("browser"))
        self.turn()
        self.refused("needs_a_person", dict(fill={}, ask=[dict(question="May I?", recommendation="Yes")]))
        self.assertEqual(self.c.all("question"), [])
        # The next thing that saves time comes instead.
        self.assertEqual([(x["title"], x.get("end"), x.get("why")) for x in self.turn()],
                         [("Do not let lint wait", "dropped", "needs_a_person"), ("Do not let browser wait", None, None)])

    def test_files_that_the_code_host_keeps_from_the_factory_stay_as_they_are(self):
        remote = dict(project="docs", repo="site", url="https://github.com/a/b.git", github_app="app", enabled=True, actions=["fetch", "publish"])
        own = {**remote, "github_app": None}
        for shut, app, other in ((False, {**remote, "project": "other"}, None), (False, {**remote, "enabled": False}, None),
                                 (False, {**remote, "actions": ["fetch"]}, None), (False, remote, own), (True, remote, {**own, "actions": ["fetch"]})):
            with self.subTest(app=app, other=other):
                self.c.put("git_remote", "app", app)
                if other:
                    self.c.put("git_remote", "own", other)
                self.assertEqual(publication.closed(self.c, "docs"), ["site/.github/workflows/*"] if shut else [])
        self.answer(offer(), offer("browser"))
        self.turn()
        self.assertIn("does not let the factory change site/.github/workflows/*.", self.ticket()["instructions"])
        self.refused("pipeline_closed", dict(fill=self.fill("lint: {}")))
        self.assertEqual((self.read("worked"), self.main()), ([], OLD))
        self.assertEqual([(x.get("end"), x.get("why")) for x in self.turn()], [("dropped", "pipeline_closed"), (None, None)])
        self.assertIn("does not let the factory change", self.shown()["picked"][0]["why"])
        # What lies outside of them goes on.
        self.plan(fills=[dict(fill=self.fill("Saturday", "hours.html"))])
        self.sync()
        ticket_prepare.schedule(self.c)
        job, = [t for t in self.c.all("ticket") if t.get("kind") == "prepare" and t["state"] == "submitted"]
        self.c.call("run", dict(ticket=job["id"]))
        self.assertEqual(self.ticket()["scope"], ["site/hours.html"])

    def test_what_gets_nowhere_is_given_up_unless_a_person_holds_it(self):
        self.turn()
        t, later = self.ticket(), 15 * DAY
        for mark in (dict(hold=True), dict(authorized=True), dict(attempt="A"), dict(state="suspended", cause="not_sent")):
            self.c.put("ticket", t["id"], dict(self.ticket(), **mark))
            self.assertEqual(self.turn(later)[0].get("end"), None, mark)
            self.c.put("ticket", t["id"], dict(self.ticket(), **{k: t.get(k) for k in mark}))
            later = 3601
        self.assertEqual(self.turn()[0]["why"], "stuck")
        self.assertEqual(self.ticket()["state"], "cancelled")

    def test_what_goes_on_by_itself_is_not_dropped(self):
        self.turn()
        t, fill = self.ticket(), dict(project="docs", state="failed", why="unavailable")
        self.c.put("ticket_fill", t["id"], dict(fill, after=core.now() + 9999))
        self.assertIsNone(self.turn()[0].get("end"), "The agent could not be reached. It is tried again.")
        self.c.put("ticket_fill", t["id"], dict(fill, state="filled"))
        self.c.put("ticket", t["id"], dict(self.ticket(), tries=4, checkpoint="C", drafted="C"))
        self.assertIsNone(self.turn()[0].get("end"), "The change is finished and only has to move.")
        self.c.put("ticket", t["id"], dict(self.ticket(), drafted=None))
        self.assertEqual(self.turn()[0]["why"], "attempt_limit")

    def test_turning_it_off_drops_what_has_not_begun(self):
        self.answer(offer(), offer("browser"))
        self.turn()
        self.set(faster_checks=False, **self.setting())
        self.assertEqual(([x["why"] for x in self.turn()], self.ticket()["state"]), (["faster_off"], "cancelled"))
        self.assertEqual(len(self.turn()), 1, "And nothing new comes.")
        self.set(**self.setting())
        self.assertEqual(self.shown()["why"], faster_checks.WHY["faster_off"], "Setting something else does not turn it on again.")

    def test_an_error_in_one_project_is_kept_to_itself(self):
        with patch.object(faster_checks, "_pick", side_effect=core.Error("no_luck")):
            self.assertEqual(self.turn(), [])
        self.assertEqual(self.shown()["problem"], "no_luck")
        self.assertEqual(len(self.turn()), 1)
        self.assertNotIn("problem", self.shown())


class Worth(Case):
    def measured(self, *waits, done=None, **more):
        """A change that landed some time ago, and what the history says now."""
        self.turn()
        t = self.work()
        self.assertEqual(t["state"], "completed", t["cause"])
        self.turn()
        self.offset += 10 * DAY
        self.history(*waits, **more)
        return self.turn()[-1]

    def test_two_that_were_not_worth_it_end_it_until_the_checks_get_slower(self):
        for n, key in enumerate(("lint", "browser")):
            self.answer(offer(key))
            self.plan(works=[NEW + f"# {key}\n"], fills=[dict(fill=self.fill("# " + key))])
            pick = self.measured(10, 10, 10)
            self.assertEqual((pick["saved_minutes_a_week"], pick["worth_it"]), (0, False))
        self.answer(offer("third"))
        self.assertEqual(len(self.turn()), 2)
        self.assertEqual((self.shown()["on"], self.shown()["why"]), (False, faster_checks.WHY["not_worth_it"]))
        self.history(10, 14, 14)
        self.assertEqual(len(self.turn()), 2, "A little slower is no reason.")
        self.history(10, 16, 16)
        self.assertEqual(len(self.turn()), 3)

    def test_more_machine_time_counts_against_it_only_where_it_can_cost_money(self):
        p, now = self.c.need("project", "docs"), core.now()
        x = dict(done=now - 10 * DAY, repositories=["site"], before=dict(site=10), machine_before=dict(site=20), seconds=60)
        for private, before, after, dearer in ((True, 20, 24, True), (True, 20, 23.9, False), (False, 20, 90, False), (None, 20, 90, False),
                                               (True, 1, 1.9, False), (True, 20, None, False), (True, None, 90, False)):
            with self.subTest(private=private, before=before, after=after):
                week = dict(start=check_history._day(now), merged=10, wait_minutes=6, **({} if after is None else dict(machine_minutes=after)))
                old = dict(x, machine_before={} if before is None else dict(site=before))
                with patch.object(check_history, "current", return_value=dict(site=dict(state="read", at=now, weeks=[week], private=private))), \
                        patch.object(faster_checks.guardrail_look, "again") as again:
                    found = faster_checks._measure(self.c, p, old)
                self.assertEqual((found["costs_more"], found["worth_it"], found["saved_minutes_a_week"]), (["site"] if dearer else [], not dearer, 40))
                self.assertEqual(again.call_count, int(dearer), "Somebody looks at once for what brings it down.")

    def test_the_machine_time_is_kept_and_shown_beside_the_wait(self):
        self.history(10, 10, machine=(20, 22))
        pick = self.measured(4, 4, machine=(50, 50))
        self.assertEqual((pick["machine_before"], pick["machine_after"], pick["saved_minutes_a_week"] > 0, pick["worth_it"]), (dict(site=21), dict(site=50), True, False))
        self.assertEqual(self.shown()["picked"][-1]["machine_minutes"], dict(site=dict(before=21, after=50, costs_more=True)))

    def test_machine_time_that_nobody_knows_is_called_that(self):
        self.measured(4, 4)
        self.assertEqual(self.shown()["picked"][-1]["machine_minutes"], dict(site=dict(before="not known", after="not known")))
        self.assertTrue(self.shown()["picked"][-1]["worth_it"])

    def test_what_agents_took_is_counted_against_it(self):
        pick = self.measured(10, 10, 9.9, merged=1)
        self.assertEqual(pick["saved_minutes_a_week"], .1)
        x = dict(pick, end=None, seconds=23)
        self.assertEqual([faster_checks._measure(self.c, self.c.need("project", "docs"), dict(x, seconds=n))["worth_it"] for n in (23, 25)], [True, False])
        t = self.ticket()
        for who, seconds in ((dict(ticket=t["id"]), 50), (dict(ticket="look", start=dict(project="docs", prepares=t["id"])), 30), (dict(ticket="other"), 900)):
            self.c.put("attempt", core.uid(), dict(who, state="completed", started=100, ended=100 + seconds, expires=0))
        self.assertEqual(faster_checks._took(self.c, t), sum(round(work.worked(a)) for a in self.c.all("attempt") if a["ticket"] != "other"))

    def test_only_the_repositories_that_changed_count_and_all_of_them(self):
        now, p = core.now(), self.c.need("project", "docs")
        week = lambda wait: [dict(start=check_history._day(now), merged=10, wait_minutes=wait)]
        x = dict(done=now - 10 * DAY, repositories=["site"], before=dict(site=10, api=10), seconds=60)
        for changed, weeks, saved in ((["site"], dict(site=week(6), api=week(90)), 40), (["api", "site"], dict(site=week(6), api=week(5)), 90),
                                      (["api", "site"], dict(site=week(6), api=[]), None)):
            with self.subTest(changed=changed, weeks=weeks), patch.object(check_history, "current", return_value={
                    name: dict(state="read", at=now, weeks=rows) for name, rows in weeks.items()}):
                self.assertEqual(faster_checks._measure(self.c, p, dict(x, repositories=changed)).get("saved_minutes_a_week"), saved)

    def test_one_that_was_worth_it_among_the_last_two_is_enough(self):
        p, x = self.c.need("project", "docs"), dict(end="measured", after=dict(site=10))
        for worth, rests in (((False,), False), ((True, False), False), ((False, True), False), ((False, False), True), ((True, False, False), True)):
            self.assertEqual(faster_checks._rests(self.c, p, [dict(x, worth_it=w) for w in worth]), rests, worth)
        self.assertTrue(faster_checks._rests(self.c, p, [*[dict(x, worth_it=False)] * 2, dict(end="dropped")]))

    def test_a_result_that_never_shows_does_not_stop_the_next_one(self):
        self.turn()
        self.work()
        self.turn()
        self.history(10, state="unreadable")
        self.assertIsNone(self.turn(20 * DAY)[0].get("end"))
        self.assertEqual(self.turn(23 * DAY)[0]["end"], "not_measured")
        self.history(10)
        self.answer(offer("browser"))
        self.assertEqual(len(self.turn()), 2)


class Pipeline(Case):
    """An owner can let agents change how the project is built, checked and released. Until then GitHub keeps them from it."""

    def setUp(self):
        super().setUp()
        self.remote = self.c.put("git_remote", "app", dict(project="docs", repo="site", url="https://github.com/a/b.git", github_app="app",
                                                           enabled=True, actions=["fetch", "publish"]))
        self.app()
        self.set(**self.setting(), pipeline=True)

    def app(self, *more, enabled=True):
        actions = ["fetch", "publish", *(more or ["pipeline"])]
        self.c.put("github_app", "app", dict(id="app", project="docs", repo="site", enabled=enabled, actions=actions,
                                             github=dict(permissions=dict(pull_requests="write"))))

    def waits(self, t):
        """It is finished, and the project lives elsewhere. So it waits until somebody sends it."""
        self.assertEqual((t["state"], t["cause"], self.main()), ("suspended", "not_sent", OLD))
        return t, self.c.need("candidate", t["candidate"])

    def done(self):
        """A pick that went as far as the factory brings it by itself."""
        self.turn()
        return self.waits(self.work())

    def asks(self, t, cand, remote=None):
        try:
            return publication.right(self.c, remote or self.remote, t, cand)
        except core.Error as e:
            self.assertEqual(e.code, "pipeline_closed")
            self.assertIn(CI, e.next)
            return next(k for k, v in publication.WHY.items() if v in e.next)

    def state(self):
        return self.c.call("start.show", dict(project="docs"))["pipeline"]

    def test_a_pick_goes_from_the_offer_to_a_finished_change_and_gets_the_right_only_then(self):
        self.assertEqual((self.state(), publication.closed(self.c, "docs")), (dict(on=True, closed=[]), []))
        t, cand = self.done()
        self.assertIn("Name each file of the pipeline", t["instructions"])
        self.assertEqual(self.asks(t, cand), dict(workflows="write"))
        self.assertEqual(self.asks(t, cand, dict(self.remote, github_app=None)), {}, "Another connection has its own rights.")
        self.assertEqual(self.asks(t, dict(cand, changed=dict(site=["hours.html"]))), {})

    def test_it_is_sent_on_top_of_what_others_did_without_another_look(self):
        t, old = self.done()
        desk, away = self.c.home.parent / "desk", self.c.home.parent / "away.git"
        git(self.c.home, "clone", "-q", "--bare", "--no-local", str(self.c.need("project", "docs")["mirrors"]["site"]), str(away))
        git(self.c.home, "clone", "-q", "--no-local", str(away), str(desk))
        (desk / "lesson.md").write_text("Never open on Sunday\n")
        git(desk, "add", ".")
        git(desk, "commit", "-qm", "a developer's change")
        git(desk, "push", "-q", "origin", "HEAD:main")
        self.c.call("git.connect", dict(id="reads", project="docs", repo="site", actions=["fetch"], url=str(away), zero_charge=True, expected=0))
        self.c.call("git.fetch", dict(id="reads", expected=self.c.need("git_remote", "reads")["rev"]))
        found = self.c.call("run", dict(ticket=t["id"], until="verify"))
        cand = self.c.need("candidate", found["candidate"])
        self.assertEqual((found["state"], cand["changed"]), ("integrating", old["changed"]))
        self.assertNotEqual(cand["bases"], old["bases"])
        self.assertEqual(self.asks(self.c.need("ticket", t["id"]), cand), dict(workflows="write"))
        self.assertEqual([x["state"] for x in self.c.need("second_look", t["id"])["looks"]], ["fine"])

    def test_every_reason_keeps_the_right_back(self):
        t, cand = self.done()
        rule = self.c.need("ticket_start", "docs")
        for why, change in (("off", dict(pipeline=None)), ("off", dict(pipeline="yes")), ("look_off", dict(look=False)), ("no_agent", dict(agent=None)), ("ask", dict(tickets="ask"))):
            with self.subTest(why=why):
                self.c.put("ticket_start", "docs", {**rule, **change})
                self.assertEqual(self.asks(t, cand), why)
                self.assertEqual((self.state()["on"], self.state()["why"]), (False, publication.WHY[why]))
        self.c.put("ticket_start", "docs", rule)
        for scope, why in ((["site/*"], "not_named"), (["site/.github/*"], "not_named"), (["site/.github/workflows/other.yml"], "not_named"), (["site/.github/workflows/*"], None)):
            with self.subTest(scope=scope):
                self.assertEqual(self.asks(dict(t, scope=scope), cand), why or dict(workflows="write"))
        row = self.c.need("second_look", t["id"])
        for change in (dict(state="wrong"), dict(state="cannot_tell"), dict(state=second_look.NOT), dict(key="other"), dict(not_shown=["docs/big.yml"])):
            with self.subTest(look=change):
                self.c.put("second_look", t["id"], dict(row, looks=[dict(row["looks"][-1], **change)]))
                self.assertEqual(self.asks(dict(t, keeps_checks=None, authorized=True), cand), "not_looked", "The owner's yes to the ticket is no look.")
        self.c.put("second_look", t["id"], row)
        for field in ("release_request", "lane_source"):
            self.assertEqual(self.asks(dict(t, **{field: dict(x=1)}), cand), "not_looked")
        for more, enabled in ((("merge",), True), ((), False)):
            self.app(*more, enabled=enabled)
            self.assertEqual(self.asks(t, cand), "no_right")
            self.assertEqual((self.state()["on"], self.state()["right_missing"], self.state()["closed"]), (True, ["site"], ["site/.github/workflows/*"]))

    def test_a_stricter_level_closes_it_again_whatever_the_setting_says(self):
        """That level wants a proof that no check was removed, and another agent's word is none."""
        t, cand = self.done()
        self.level("standard")
        self.assertEqual((self.asks(t, cand), self.state()["on"]), (dict(workflows="write"), True))
        self.level("regulated")
        self.assertEqual(self.asks(t, cand), "regulated")
        self.assertEqual((self.state()["on"], self.state()["why"], self.state()["closed"]), (False, publication.WHY["regulated"], ["site/.github/workflows/*"]))
        self.level("standard")
        self.assertTrue(self.state()["on"], "It was allowed for this level.")
        # Nobody can allow it for the stricter one, and what is set there does not open it for a looser one later.
        self.level("regulated")
        with self.assertRaises(core.Error) as e:
            self.set(**self.setting(), pipeline=True)
        self.assertEqual(e.exception.code, "invalid_start")
        self.set(**self.setting())
        self.level("standard")
        self.assertEqual((self.asks(t, cand), self.state()["why"]), ("off", publication.WHY["off"]))

    def test_without_the_setting_all_is_as_before(self):
        self.set(**self.setting(), pipeline=False)
        self.assertEqual(self.state()["closed"], ["site/.github/workflows/*"])
        self.answer(offer(), offer("browser"))
        self.turn()
        self.assertIn("does not let the factory change site/.github/workflows/*.", self.ticket()["instructions"])
        self.refused("pipeline_closed", dict(fill=self.fill("lint: {}")))

    def test_a_ticket_of_a_person_waits_for_the_look_too(self):
        """The approval of the ticket does not stand in for it: nobody has seen the change then."""
        self.turn()
        t = self.c.put("ticket", self.ticket()["id"], dict(self.ticket(), keeps_checks=None, **self.fill("lint: {}"), profile="writer", authorized=True))
        hidden = dict(asked="cannot_tell")
        self.plan(looks=["fail", "fail", hidden])
        for _ in range(2):
            t = self.run_it()
            self.assertEqual((t["state"], t["cause"], self.main()), ("repair", "look_required", OLD))
            self.offset += 400
        self.waits(self.run_it())
        self.assertEqual(self.read("worked")[2]["untrusted_second_look"]["not_clear"], ["asked"])

    def test_what_the_agent_could_not_read_holds_back_a_ticket_of_a_person_too(self):
        """It said that all is fine, but it has not seen the change to the pipeline."""
        self.turn()
        t = self.c.put("ticket", self.ticket()["id"], dict(self.ticket(), keeps_checks=None, **self.fill("lint: {}"), profile="writer", authorized=True))
        self.plan(works=[NEW + "# " + "x" * (second_look.ONE + 10) + "\n", NEW])
        t = self.run_it()
        self.assertEqual((t["state"], t["cause"], self.main()), ("repair", "look_required", OLD))
        self.assertEqual(self.c.need("second_look", t["id"])["looks"][-1]["state"], "cannot_tell")
        self.offset += 400
        self.waits(self.run_it())

    def test_sending_by_itself_asks_for_the_right_as_well(self):
        """Nobody is there who would see that the files of the pipeline go out. So the owner's answer counts at that moment."""
        import follow

        t, cand = self.done()
        asked, there = [], {}

        def away(c, r, *args, rights=None, **_):
            asked.append((args[0], rights))
            if args[0] == "push":
                sha, ref = args[-1].split(":")
                there[ref] = sha
            return f"{there[args[-1]]}\t{args[-1]}" if args[0] == "ls-remote" and args[-1] in there else ""

        def send():
            asked.clear()
            box = self.c.get(follow.BOX, t["id"])
            if box:
                self.c.put(follow.BOX, t["id"], dict(box, again=0))
            with patch.object(publication, "invoke", away), patch.object(publication, "check_bases", lambda *_, **__: None):
                follow._send(self.c, self.c.need("ticket", t["id"]), "send")
            return [rights for what, rights in asked if what == "push"], self.c.need(follow.BOX, t["id"])["problem"]

        self.set(**self.setting(), pipeline=False)
        self.assertEqual(send(), ([], "pipeline_closed"))
        self.assertEqual(self.c.all("git_effect"), [])
        self.set(**self.setting(), pipeline=True)
        self.assertEqual(send(), ([dict(workflows="write")], None))
        self.assertEqual(there, {"refs/heads/agent/" + t["id"]: cand["pins"]["site"]})

    def test_a_look_from_before_the_yes_is_made_again(self):
        """Without the yes, a change could be found fine although a part of it had not been shown."""
        rule = self.c.need("ticket_start", "docs")
        self.c.put("git_remote", "app", dict(self.remote, enabled=False))
        self.turn()
        self.plan(looks=[dict(asked="cannot_tell")])
        self.assertEqual(self.work()["cause"], "look_required")
        t = self.ticket()
        row = self.c.need("second_look", t["id"])
        self.c.put("second_look", t["id"], dict(row, looks=[dict(row["looks"][-1], state="fine", not_shown=["docs/big.yml"])]))
        self.c.put("git_remote", "app", self.remote)
        self.assertEqual(self.c.need("ticket_start", "docs"), rule)
        self.offset += 400
        self.waits(self.run_it())
        looks = self.c.need("second_look", t["id"])["looks"]
        self.assertEqual([(x["state"], x.get("not_shown")) for x in looks], [("fine", ["docs/big.yml"]), ("fine", None)])

    def guide(self):
        """What the agent that looks at it was told."""
        guides, real = [], looked.intake._place

        def keep(root, name, data, *more):
            if name == "README.md":
                guides.append(data.decode())
            return real(root, name, data, *more)

        with patch.object(looked.intake, "_place", keep):
            self.done()
        return guides[-1]

    def test_the_agent_is_told_to_keep_the_product_as_it_is(self):
        self.assertEqual(self.guide(), second_look.GUIDE + second_look.ONLY)

    def test_it_needs_its_own_yes_and_an_agent_that_looks(self):
        self.set(**self.setting())
        self.assertTrue(self.state()["on"], "Another change of the setting keeps it.")
        for bad in (dict(look=False), dict(agent=None), dict(tickets="ask"), dict(pipeline="yes")):
            with self.subTest(bad=bad), self.assertRaises(core.Error) as e:
                self.c.call("start.set", {**dict(project="docs", expected=self.c.need("ticket_start", "docs")["rev"], tickets="everything", pipeline=True), **self.setting(), **bad})
            self.assertEqual(e.exception.code, "invalid_start")
        self.set(**self.setting(), look=False)
        self.set(**self.setting(), look=True)
        self.assertEqual(self.state()["why"], publication.WHY["off"], "It does not come back by itself.")
        ask = dict(project="docs", expected=self.c.need("ticket_start", "docs")["rev"], tickets="everything", **self.setting())
        self.assertNotIn("what gets which credentials", self.c.call("start.set", ask)["effect"])
        self.assertIn("what gets which credentials", self.c.call("start.set", dict(ask, pipeline=True))["effect"])


def load_tests(*_):
    return unittest.TestSuite(case(name) for case in (Picks, Guards, Worth, Pipeline) for name in vars(case) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
