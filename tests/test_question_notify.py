"""Keep individual decision notifications current at the committed handoff to chat."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helper import ROOT

sys.path.insert(0, str(ROOT / "engine"))
import core
import signals


class QuestionNotify(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.c = c = core.Context(base / "home", core.uid(), True)
        self.addCleanup(c.close)
        c.call("project.create", {"id": "books"})
        ticket = c.call("ticket.submit", dict(project="books", title="Update pickup window"))
        self.fields = dict(project="books", rule="hold", tickets=[ticket["id"]], scope="desk",
                           fields=["hours"], question="How long?", options=[12, 24], recommendation="12",
                           audience=["director", "owner"], evidence=["terms"])
        self.question = c.call("decision.ask", self.fields)
        c.call("integrations.configure", dict(id="desk", provider="slack", project="books",
               actions=["chat", "notify"], target="staff", channel="public", members={"reader": "director"},
               origin="https://staff.invalid", consent=True))
        self.args = dict(route="desk", question=self.question["id"])
        self.http = self.enterContext(patch.object(signals, "http", return_value={"ts": "12.3"}))
        c.commit()

    def race(self, op, **args):
        c = self.c
        changed = []
        unlock = c.unlock

        def intervene():
            ready = not changed and any(r["state"] == "uncertain" for r in c.all("effect"))
            unlock()
            if ready:
                other = core.Context(c.home, core.uid())
                try:
                    changed.append(other.call(op, args))
                    other.unlock()
                finally:
                    other.close()

        with patch.object(c, "unlock", side_effect=intervene):
            result = c.call("chat.notify", self.args)
        self.assertEqual(len(changed), 1)
        return result

    def cancelled(self, result):
        self.http.assert_not_called()
        self.assertEqual(result["state"], "superseded")
        self.assertEqual(result["reason"], "question_changed")
        self.assertNotIn("receipt", result)
        self.assertNotIn(self.question["question"], str(result))
        self.c.commit()
        self.assertEqual(self.c.call("effects.reconcile", {"effect": result["id"]}), result)

    def test_answered_during_reservation(self):
        result = self.race("decision.answer", question=self.question["id"], expected=self.question["rev"],
                           answer={"hours": 12})
        self.cancelled(result)
        with self.assertRaisesRegex(core.Error, "audience"):
            self.c.call("chat.notify", self.args)
        self.assertFalse(self.c.all("release"))
        self.assertFalse(self.c.all("attempt"))

    def test_reworded_question_can_send_only_the_new_version(self):
        revised = dict(self.fields, question="Which pickup window?")
        result = self.race("decision.ask", **revised)
        self.cancelled(result)
        current = self.c.call("chat.notify", self.args)
        self.assertNotEqual(current["id"], result["id"])
        self.assertEqual(current["state"], "delivered")
        self.assertEqual(self.c.call("chat.notify", self.args), current)
        self.http.assert_called_once()
        self.assertIn(revised["question"], self.http.call_args.args[3]["text"])

    def test_unrelated_change_and_an_uncertain_reply(self):
        self.http.side_effect = core.Error("unavailable")
        result = self.race("ticket.submit", project="books", title="Unrelated label")
        self.assertEqual(result["state"], "uncertain")
        self.assertEqual(self.c.call("chat.notify", self.args), result)
        self.http.assert_called_once()
