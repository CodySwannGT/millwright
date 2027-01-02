"""How much of people's time a project's tickets need."""
import unittest
from unittest.mock import patch

import test_ticket_start as shared
from test_ticket_start import core, work


class People(shared.Local):
    def one(self, title, **fields):
        return self.ticket(title=title, authorized=False, **fields)

    def shown(self):
        return self.c.call("start.show", dict(project="shop"))["people"]

    def done(self, t):
        return work.transition(self.c, self.c.need("ticket", t["id"]), "completed", "it is live")

    def ask(self, t, rule, hours=None, **who):
        q = self.c.call("decision.ask", dict(project=t["project"], tickets=[t["id"]], rule=rule, scope="shop", audience=["owner"], fields=["hours"],
                                             question="How long?", options=[1, 2], recommendation="1", evidence=["terms"]))
        if hours is None:
            return
        self.offset += hours * 3600
        self.c.call("decision.answer", dict(question=q["id"], expected=q["rev"], answer={"hours": 2}, rationale="It is enough", **who))

    def test_what_needed_somebody_is_told_apart_from_what_went_by_itself(self):
        self.assertEqual(self.shown(), dict(days=30, finished=0, by_themselves=0, somebody_had_to=dict(questions=0, approvals=0, restarts=0),
                                            open_questions=0, hours_to_an_answer=None))
        alone, asked, agent, approved, stopped = (self.one(k) for k in ("alone", "asked", "agent", "approved", "stopped"))
        self.ask(asked, "late", 2, respondent_kind="human")
        self.ask(asked, "early", 6)  # Nobody said who answered. That counts as a person.
        self.ask(agent, "spare", 9, respondent_kind="agent")
        revise = lambda t, **changes: self.c.call("ticket.revise", dict(ticket=t["id"], expected=self.c.need("ticket", t["id"])["rev"], changes=changes))
        revise(approved, authorized=True)
        work.transition(self.c, self.c.need("ticket", stopped["id"]), "suspended", "agent_failed")
        revise(stopped, instructions="Use the other form")
        revise(alone, instructions="The factory fills in a ticket in the same way")
        for t in (alone, asked, agent, approved, stopped):
            self.done(t)
        open_ = self.one("open")
        self.ask(open_, "later")
        expected = dict(days=30, finished=5, by_themselves=2, somebody_had_to=dict(questions=2, approvals=1, restarts=1),
                        open_questions=1, hours_to_an_answer=dict(middle=4, longest=6))
        self.assertEqual(self.shown(), expected)
        # Another project does not count, and neither does what the factory asks an agent for.
        self.c.call("project.create", dict(id="other"))
        there = self.one("there", project="other")
        self.ask(there, "answered", 50, respondent_kind="human")
        self.ask(there, "waiting")
        self.assertEqual({k: v for k, v in self.c.call("start.show", dict(project="other"))["people"].items() if k != "somebody_had_to"},
                         dict(days=30, finished=0, by_themselves=0, open_questions=1, hours_to_an_answer=dict(middle=50, longest=50)))
        self.c.put("ticket", "advice", dict(self.c.need("ticket", alone["id"]), role="foreman"), 0)
        self.assertEqual(self.shown(), expected)
        # A month later it is no longer recent. A ticket that somebody had to help then still needed help.
        self.offset += 31 * 86400
        self.c.put("ticket", alone["id"], dict(self.c.need("ticket", alone["id"]), note="It was finished long ago"))
        late = self.one("late")
        self.done(late)
        self.assertEqual(self.shown(), dict(expected, finished=1, by_themselves=1, somebody_had_to=dict(questions=0, approvals=0, restarts=0), hours_to_an_answer=None))

    def test_thirty_days_are_counted_to_the_second(self):
        clock, real = [core.now() + 100], core.Context.event

        def event(c, *a):
            clock[0] += 1  # A second passes between the ticket and its entry in the log.
            return real(c, *a)
        with patch("time.time", side_effect=lambda: clock[0]):
            t = self.one("edge")
            with patch.object(core.Context, "event", event):
                t = self.done(t)
            at, = self.c.db.execute("select max(at) from events where kind='ticket' and id=?", (t["id"],)).fetchone()
            self.assertEqual(at, t["updated"] + 1)
            for days, more, finished in ((29, 0, 1), (30, 0, 1), (30, 1, 0)):
                clock[0] = at + days * 86400 + more
                self.assertEqual(self.shown()["finished"], finished, (days, more))


def load_tests(*_):
    return unittest.TestSuite(People(name) for name in vars(People) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
