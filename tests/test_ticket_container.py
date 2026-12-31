"""Tickets that start by themselves, with every agent in its real container. Needs Docker, so the hosted checks leave it out."""
import unittest

import test_ticket_agent as shared


class Container(shared.Case):
    def contain(self):
        self.assertTrue(self.c.call("commission", {})["qualified"])

    def test_a_tracker_ticket_is_done_by_an_agent_in_its_container(self):
        self.set()
        self.sync()
        self.agent(argv=["python3", "-ISc", shared.AGENT])
        t = self.complete()
        done = self.c.call("run", dict(ticket=t["id"]))
        self.assertEqual(done["state"], "completed", done)
        attempt = self.c.need("attempt", done["last_attempt"])
        self.assertEqual((attempt["route"]["profile"], attempt["start"]["origin"]), ("writer", "team"))
        self.assertFalse(self.of("1")["authorized"])


def load_tests(*_):
    return unittest.TestSuite(Container(name) for name in vars(Container) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
