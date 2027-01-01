"""Would we know if a change made things better for the people who use it? An agent proposes, the owner picks, and the pick is
measured."""
import json
import sys
import unittest
from unittest.mock import patch

from helper import ROOT
import test_guardrail_answers as shared

sys.path.insert(0, str(ROOT / "engine"))
try:
    import core
    import guardrail_answers as answers
    import guardrail_look
    import guardrail_outcome as outcome
finally:
    sys.path.pop(0)

ASK = "running.outcome"
MEASURE = dict(metric="booked", denominator="started", cohort="web", source="events table, src/track.py", window=0, min_sample=3,
               baseline=.31, guardrails=dict(cancelled=1), privacy="Counts only, no names", stop="More cancellations than allowed")
TRACK = "def finish(order):\n    emit('booked', order.day)\n"


def offer(name="finished", **changes):
    measure = {k: v for k, v in dict(MEASURE, **changes).items() if v is not None}
    return dict(id=name, title="More people finish the booking they started", tradeoffs="The events exist since May.",
                spending="none", measure=measure)


class Outcome(shared.Case):
    def setUp(self):
        super().setUp()
        self.start()
        self.commit(**{"scan.yml": shared.WORKFLOW, "track.py": TRACK})

    def track(self):
        return self.cite(2, "track.py")

    def look(self, name="look"):
        given = self.c.call("guardrail.look", dict(project="p", output=str(self.root / name), all=True))
        self.folder = self.root / name
        return json.loads((self.folder / "questions.json").read_text())

    def report(self, asked, **row):
        path = self.folder / "report.json"
        path.write_text(json.dumps(dict(look=asked["look"], answers=[dict(dict(question=ASK, why="Synthetic reason"), **row)])))
        return self.c.call("guardrail.record", dict(project="p", report=str(path)))

    def events(self, name, booked=2, people=3, cancelled=0):
        o, rows = self.c.need("objective", name), []
        for n in range(people):
            kinds = ["eligible", "exposure", "started"] + ["booked"] * (n < booked) + ["cancelled"] * (n < cancelled)
            rows += [dict(id=f"{kind}-{n}", subject=f"s{n}", cohort="web", kind=kind, at=core.now(), release="r1",
                          source=MEASURE["source"]) for kind in kinds]
        self.c.call("objective.record", dict(id=name, revision=o["rev"], events=rows))

    def mission(self, human=False):
        seen = self.c.call("mission.status", dict(project="p"))
        return [(check["reason"], check["owner"]) for m in seen["missions"] for check in m["checks"]
                if m["id"] not in ("auto-project",)]

    def state(self):
        q = self.question(ASK)
        return q["state"], q["reason"], q["next"]

    def test_an_agent_proposes_the_owner_picks_and_the_objective_answers_from_then_on(self):
        asked = self.look()
        self.assertEqual(asked["objectives"], [])
        self.assertIn("counterweight", (self.folder / "README.md").read_text())
        self.assertEqual(self.report(asked, state="partial", evidence=[self.track()], options=[offer(), offer("second")])["refused"], [])
        self.assertEqual(self.state(), ("partial", "recorded", "choose"))
        self.assertEqual(self.mission(), [("outcome_proposed", "human")])

        picked = self.choose("finished", ASK, respondent_kind="human")
        self.assertEqual((picked["choice"]["objective"], "ticket" in picked["choice"]), ("p-finished", False))
        saved = self.c.need("objective", "p-finished")
        self.assertEqual({k: saved[k] for k in MEASURE}, MEASURE)
        # Both reports say the same, and only one of them has something to do.
        self.assertEqual(self.state(), ("partial", "measurements_missing", None))
        self.assertEqual(self.mission(), [("measurements_missing", "agent")])
        self.assertFalse(self.question(ASK)["seen_working"])

        self.events("p-finished")
        self.assertEqual(self.state(), ("covered", "objective_measured", None))
        self.assertTrue(self.question(ASK)["seen_working"])
        self.assertEqual(self.mission(), [("objective_measured", "none")])

    def test_what_was_picked_stays_and_a_second_one_can_follow(self):
        self.answer(ASK, "missing", options=[offer(), offer("second")])
        self.choose("finished", ASK)
        self.choose("second", ASK)
        self.events("p-second")
        self.assertEqual(self.state()[:2], ("covered", "objective_measured"))
        # Somebody looks again and does not know about it.
        self.answer(ASK, "missing")
        self.assertEqual(self.state(), ("covered", "objective_measured", None))
        self.assertEqual({row["id"] for row in self.question(ASK)["evidence"]}, {"p-finished", "p-second"})
        with self.assertRaises(core.Error) as raised:
            self.choose("finished", ASK)
        self.assertEqual(raised.exception.code, "no_open_gap")

    def test_without_todays_value_it_opens_a_ticket_to_find_it(self):
        self.answer(ASK, "missing", options=[offer(baseline=None)])
        picked = self.choose("finished", ASK)
        ticket = self.c.need("ticket", picked["choice"]["ticket"])
        self.assertFalse(ticket["authorized"])
        self.assertIn("today's value", ticket["instructions"])
        self.assertIn('"metric":"booked"', ticket["instructions"])
        self.assertEqual(self.c.all("objective"), [])
        self.assertEqual(self.state()[2], "approve")

    def test_an_objective_that_exists_already_is_recognized(self):
        self.c.call("objective.set", dict(MEASURE, id="bookings", project="p"))
        self.c.call("objective.set", dict(MEASURE, id="speed", project="p", metric="passed"))
        self.events("bookings")
        asked = self.look()
        self.assertEqual([(o["id"], o["metric"], o["out_of"], o["must_not_get_worse"], o["reason"]) for o in asked["objectives"]],
                         [("bookings", "booked", "started", ["cancelled"], "objective_measured"),
                          ("speed", "passed", "started", ["cancelled"], "measurements_missing")])
        self.assertNotIn("events table", json.dumps(asked["objectives"]))  # Where the numbers are is the owner's.
        self.assertEqual(self.report(asked, state="missing", objectives=["bookings"])["refused"], [])
        self.assertEqual(self.state(), ("covered", "objective_measured", None))
        self.assertEqual([row["id"] for row in self.question(ASK)["evidence"]], ["bookings"])

    def test_one_that_only_measures_the_work_does_not_answer(self):
        self.c.call("objective.set", dict(MEASURE, id="speed", project="p", metric="passed"))
        self.events("speed", booked=0)
        self.answer(ASK, "missing")
        self.assertEqual(self.state()[:2], ("missing", "recorded"))

    def test_worse_than_wanted_is_an_answer_too(self):
        self.answer(ASK, "missing", options=[offer()])
        self.choose("finished", ASK)
        self.events("p-finished", cancelled=2)
        self.assertEqual(self.state(), ("covered", "guardrail_breach", None))

    def test_a_product_that_measures_it_itself_needs_no_objective(self):
        self.answer(ASK, "covered", evidence=[self.track()])
        self.assertEqual(self.state(), ("covered", "recorded", None))
        self.assertEqual(self.mission(), [("outcome_covered", "none")])
        # An objective that has no data yet does not take that away.
        self.c.call("objective.set", dict(MEASURE, id="bookings", project="p"))
        self.answer(ASK, "covered", evidence=[self.track()], objectives=["bookings"])
        self.assertEqual(self.state(), ("covered", "recorded", None))

    def test_not_needed_is_fine(self):
        self.answer(ASK, "not_needed", why="Three colleagues use it.")
        self.assertEqual(self.state(), ("not_needed", "recorded", None))
        self.assertEqual(self.mission(), [("outcome_not_needed", "none")])

    def test_without_an_answer_nothing_changes(self):
        with patch("guardrails.coverage", side_effect=AssertionError("read for nothing")):
            self.assertEqual(self.mission(), [("outcomes_undefined", "agent")])
        self.answer(ASK, "missing")
        self.assertEqual(self.mission(), [("outcomes_undefined", "agent")])
        self.answer(ASK, "unknown", ask_client="What matters most to you?")
        self.assertEqual(self.mission(), [("outcome_question", "human")])

    def test_a_number_alone_or_a_made_up_one_is_refused(self):
        for changes, code in ((dict(guardrails={}), "counterweight_missing"), (dict(guardrails=None), "invalid_measure"),
                              (dict(guardrails=dict(booked=1)), "invalid_measure"), (dict(metric="started"), "invalid_measure"),
                              (dict(baseline="about a third"), "invalid_measure"), (dict(min_sample=0), "invalid_measure"),
                              (dict(window=-1), "invalid_measure"), (dict(window="a day"), "invalid_measure"),
                              (dict(metric="people who booked"), "invalid_id"), (dict(cohort=7), "invalid_id"),
                              (dict(source=""), "invalid_measure"), (dict(privacy=None), "invalid_measure"),
                              (dict(target=.5), "invalid_measure"), (dict(direction=["up"]), "invalid_measure"), (dict(stop="x" * 301), "invalid_measure")):
            with self.subTest(changes=changes), self.assertRaises(core.Error) as raised:
                self.answer(ASK, "missing", options=[offer(**changes)])
            self.assertEqual(raised.exception.code, code)
        for bad in ("x" * 99, "a b"):
            with self.subTest(bad), self.assertRaises(core.Error) as raised:
                self.answer(ASK, "missing", options=[offer(bad)])
            self.assertEqual(raised.exception.code, "invalid_id")
        self.assertIsNone(self.c.get("guardrail_answer", answers.key("p", ASK)))

    def test_a_refused_proposal_says_what_is_wrong_with_it(self):
        """A good answer was lost once because one text was 29 characters too long and nothing said so."""
        def told(**more):
            asked = self.look(core.uid())
            refused = self.report(asked, state="missing", options=[dict(offer(), **more)])["refused"]
            return [(r["code"], r.get("detail", "")) for r in refused]

        self.assertEqual(told(tradeoffs="x" * 600), [])
        (code, said), = told(tradeoffs="x" * 601)
        self.assertEqual((code, said), ("invalid_options", "tradeoffs takes 1 to 600 characters on one line, without a credential."))
        self.assertIn("title takes 1 to 120", told(title="x" * 121)[0][1])
        self.assertIn("spending (none, required or unknown), and measure", told(spending="little")[0][1])
        self.assertIn("privacy takes 1 to 300", told(measure=dict(offer()["measure"], privacy=""))[0][1])
        for limit in ("`tradeoffs` of an option have at most 600", "`title` has at most 120"):
            self.assertIn(limit, guardrail_look.GUIDE)

    def test_only_this_question_takes_measures_and_objectives(self):
        self.c.call("objective.set", dict(MEASURE, id="bookings", project="p"))
        for extra, code in ((dict(options=[offer()]), "invalid_options"), (dict(objectives=["bookings"]), "invalid_answer")):
            with self.subTest(extra=extra), self.assertRaises(core.Error) as raised:
                self.answer("running.alarms", "missing", **extra)
            self.assertEqual(raised.exception.code, code)
        # A report is not refused for it. It never decided about options of other questions.
        asked = self.look()
        self.assertEqual(self.report(asked, question="running.alarms", state="missing", options=[offer()])["refused"], [])
        self.assertNotIn("options", self.c.need("guardrail_answer", answers.key("p", "running.alarms")))

    def test_an_objective_of_another_project_is_not_taken(self):
        self.c.put("objective", "theirs", dict(MEASURE, project="q"))
        for names in (["theirs"], ["nobody"]):
            with self.subTest(names), self.assertRaises(core.Error) as raised:
                self.answer(ASK, "missing", objectives=names)
            self.assertEqual(raised.exception.code, "unknown_objective")
        self.assertEqual(self.look()["objectives"], [])

    def test_a_name_that_is_taken_is_never_written_over(self):
        self.c.call("objective.set", dict(MEASURE, id="p-finished", project="p", baseline=.5))
        self.answer(ASK, "missing", options=[offer()])
        with self.assertRaises(core.Error) as raised:
            self.choose("finished", ASK)
        self.assertEqual(raised.exception.code, "objective_exists")
        self.assertEqual(self.c.need("objective", "p-finished")["baseline"], .5)

    def test_a_question_of_the_projects_own_can_take_its_place(self):
        self.answer("running.guests", "missing", ask="Do more guests come back?", replaces=ASK, options=[offer()])
        self.choose("finished", "running.guests")
        self.events("p-finished")
        q = self.question("running.guests")
        self.assertEqual((q["state"], q["reason"]), ("covered", "objective_measured"))

    def test_what_a_person_says_still_counts(self):
        self.answer(ASK, "missing", options=[offer()])
        self.choose("finished", ASK)
        self.c.call("guardrail.correct", dict(project="p", question=ASK, state="not_needed", said="Nobody would act on it",
                                              expected=self.question(ASK)["revision"]))
        self.assertEqual(self.question(ASK)["state"], "not_needed")

    def test_not_needed_stays_with_an_objective(self):
        self.c.call("objective.set", dict(MEASURE, id="bookings", project="p"))
        self.events("bookings")
        self.answer(ASK, "not_needed", objectives=["bookings"])
        self.assertEqual(self.state(), ("not_needed", "recorded", None))

    def test_what_the_objective_answers_needs_no_other_look(self):
        """The cited line is gone. That would matter only without an objective."""
        self.answer(ASK, "partial", evidence=[self.track()], options=[offer()])
        self.choose("finished", ASK)
        self.events("p-finished")
        self.commit(**{"track.py": "def finish(order):\n    return order\n"})
        self.assertEqual(self.state(), ("covered", "objective_measured", None))
        self.assertNotIn(ASK, self.steps("recheck"))

    def test_leaving_the_objectives_out_keeps_them(self):
        self.c.call("objective.set", dict(MEASURE, id="bookings", project="p"))
        self.answer(ASK, "missing", objectives=["bookings"])
        self.answer(ASK, "missing")
        self.assertEqual(self.state()[1], "measurements_missing")
        self.answer(ASK, "missing", objectives=[])
        self.assertEqual(self.state()[1], "recorded")

    def test_both_picks_are_kept(self):
        self.answer(ASK, "missing", options=[offer(), offer("second")])
        self.choose("finished", ASK)
        self.events("p-finished", booked=0, people=1)
        self.choose("second", ASK)
        self.assertEqual({row["id"] for row in self.question(ASK)["evidence"]}, {"p-finished", "p-second"})

    def test_a_declined_proposal_stays_declined(self):
        self.answer(ASK, "missing", options=[offer()])
        self.choose("none", ASK)
        self.assertEqual(self.state(), ("missing", "recorded", None))
        self.assertEqual(self.c.all("objective"), [])


def load_tests(*_):
    return unittest.TestSuite(Outcome(name) for name in vars(Outcome) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
