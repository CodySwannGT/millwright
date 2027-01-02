"""Tickets that start by themselves, with every agent in its real container. Needs Docker, so the hosted checks leave it out."""
from contextlib import nullcontext
import json
import os
import signal
import subprocess
import time
import traceback
import unittest
from unittest.mock import patch

import test_error_reports as reports
import test_ticket_agent as shared
from test_ticket_agent import agents
import test_ticket_prepare as prepare
from test_cut_off import late, worker_io

PREPARER = """import json, pathlib, sys
data = json.load(sys.stdin)
known = sys.argv[2:]  # The words that the test gave to the project. Without any there is no such file.
look = next(pathlib.Path().glob("look-*"), None)
if look:  # The same agent looks at the finished change.
    given, diff = json.loads((look / "ticket.json").read_text()), (look / "change.diff").read_text()
    assert data["role"] == "foreman" and sorted(map(str, pathlib.Path().iterdir())) == ["_known.md"] * bool(known) + [str(look)]
    added = [line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")]
    after = "".join(p.read_text() for p in (look / "source/site").iterdir() if p.is_file())
    assert len(added) == 1 and added[0] in after and "report.json" in (look / "README.md").read_text() and given["acceptance"]
    (look / "report.json").write_text(json.dumps(dict(ticket=given["ticket"], asked="fine", broken="fine", extra="fine", findings=[])))
    print(json.dumps(dict(outcome="edited", model="local", usage=dict(input=0, output=0))))
    sys.exit()
here = pathlib.Path("prepare")
assert data["role"] == "foreman" and sorted(map(str, pathlib.Path().iterdir())) == ["_known.md"] * bool(known) + ["prepare"]
assert all(word in pathlib.Path("_known.md").read_text() for word in known) and "`_known.md`" in (here / "README.md").read_text()
given = json.loads((here / "ticket.json").read_text())
assert "report.json" in (here / "README.md").read_text() and "Friday" in (here / "source/site/hours.html").read_text()
assert "Saturday is missing" in given["text"], given
fill = {k: v for k, v in json.loads(sys.argv[1]).items() if k in given["fill_in"]}
(here / "report.json").write_text(json.dumps(dict(ticket=given["ticket"], fill=fill)))
print(json.dumps(dict(outcome="edited", model="local", usage=dict(input=0, output=0))))"""

# It does what its ticket says, and the first time it also notices something else.
NOTICER = """import json, pathlib, sys
given = json.load(sys.stdin)
work, found = given["work"], []
if work["title"] == "Saturday hours":
    page, line = pathlib.Path("site/hours.html"), "Saturday 9-13"
    assert "does not belong to this ticket" in given["notice"]
    found = [dict(title="Phone number is missing", problem="Saturday is missing here as well: no phone number.", where="site/about.html")]
else:
    page, line = pathlib.Path("site/about.html"), "Phone 555 0100"
page.write_text(page.read_text() + line + "\\n")
print(json.dumps(dict(outcome="edited", noticed=found)))"""
# Changes one page and hangs. Whoever finds that page changed does the rest, and writes down what it was told.
HALF = """import json, pathlib, sys, time
given, page = json.load(sys.stdin), pathlib.Path("site/hours.html")
if "Saturday" not in page.read_text():
    page.write_text(page.read_text() + "Saturday 9-13\\n")
    time.sleep(600)
pathlib.Path("site/sign.html").write_text(str(given["unfinished"]["files"]))
print(json.dumps(dict(outcome="edited")))"""
PHONE = dict(value="Customers can call", scope=["site/about.html"], acceptance=["The page shows a phone number"],
             verification={"The page shows a phone number": dict(path="site/about.html", contains="555 0100")}, instructions="Add one line.")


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


    def test_a_killed_process_leaves_no_container_and_the_ticket_goes_on(self):
        self.set()
        self.sync()
        self.agent(argv=["python3", "-ISc", shared.AGENT])
        ticket, home, ident = self.complete()["id"], self.c.home, self.c.instance
        self.c.unlock()
        self.c.close()
        child = os.fork()
        if not child:
            native = agents.native

            def slow(*a):
                command, name = native(*a)
                return [*command[:-1], "import time; time.sleep(600)"], name
            try:
                os.setsid()
                agents.native = slow
                shared.work.run(shared.core.Context(home, ident, True), dict(ticket=ticket))
            except BaseException:
                traceback.print_exc()
            finally:
                os._exit(1)
        listed = lambda: subprocess.run(["docker", "ps", "-q", "--filter", "name=" + name], capture_output=True, text=True, check=True).stdout.split()
        self.c, name, until = shared.core.Context(home, ident, True), None, time.monotonic() + 60
        while time.monotonic() < until and not (name and listed()):
            self.c.unlock()
            name = next((a["container"] for a in self.c.all("attempt") if a.get("container") and a["state"] == "active"), None)
            time.sleep(.2)
        self.assertTrue(name and listed(), self.c.all("attempt"))
        os.killpg(child, signal.SIGKILL)
        os.waitpid(child, 0)
        self.c.lock()
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True, paused=False))
        self.sync()
        self.c.call("tick", {})
        done = self.c.need("ticket", ticket)
        self.assertEqual((done["state"], done["tries"], listed()), ("completed", 2, []), done)


    def test_an_agent_that_hangs_leaves_its_half_and_the_next_one_finishes(self):
        """The tools in the image decide whether work is saved on the way, so this needs the real one."""
        self.set()
        self.sync()
        self.agent(argv=["python3", "-ISc", HALF])
        self.complete(scope=["site/hours.html", "site/sign.html"])
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True, paused=False))
        with patch.object(worker_io, "EVERY", 1):
            for ends, state, cause in ((late, "suspended", "agent_timeout"), (nullcontext, "completed", "release active")):
                self.sync()
                with ends():
                    self.c.call("tick", {})
                self.offset += 60
                t = self.of("1")
                self.assertEqual((t["state"], t["cause"]), (state, cause), t)
        mirror = self.c.need("project", "docs")["mirrors"]["site"]
        show = lambda name: subprocess.run(["git", "-C", mirror, "show", "main:" + name], capture_output=True, text=True, check=True).stdout
        self.assertEqual((show("hours.html"), show("sign.html"), t["tries"]), ("Friday 9-17\nSaturday 9-13\n", "['site/hours.html']", 2))


class Prepared(prepare.Case):
    launch = staticmethod(agents.launch)

    def setUp(self):
        super().setUp()
        self.contain()
        self.c.delete("profile", "anybody")

    contain = Container.contain

    def agent(self, key, role, *argv):
        self.c.call("profile.put", dict(
            id=key, provider="external", roles=[role], projects=["shop2"], image=shared.IMAGE, authorized=True,
            argv=["python3", "-ISc", *argv], expires=shared.core.now() + 10**6, expected=self.c.get("profile", key, {}).get("rev", 0)))

    def looks(self):
        """What the other agent said about the finished changes, from its own container."""
        found = self.c.call("start.show", dict(project="shop2"))["look"]
        return found["results"] if not found["not_looked"] else found["not_looked"]

    def test_a_sentence_in_the_tracker_is_filled_in_and_done_in_two_containers(self):
        self.c.call("ontology.put", dict(project="shop2", id="late-opening", scope="shop", aliases=[], meaning="After six in the evening", source="Plan"))
        self.agent("reader", "foreman", PREPARER, json.dumps(prepare.FILL), "late-opening", "After six in the evening")
        self.agent("writer", "implementation", shared.AGENT)
        self.turn_on(agent=dict(profile="reader", revision=2, until=shared.core.now() + 10**5, seconds=600))
        self.new()
        self.assertIn("missing_scope", self.gaps())
        self.turn()
        self.assertEqual((self.row()["state"], self.gaps()), ("filled", []), getattr(self, "error", None))
        done = self.c.call("run", dict(ticket=self.of("1")["id"]))
        self.assertEqual((done["state"], done["authorized"]), ("completed", False), done)
        jobs = {t["kind"] if t.get("kind") else "work": self.c.need("attempt", t["last_attempt"])["route"]["profile"]
                for t in self.c.all("ticket") if t.get("last_attempt")}
        self.assertEqual(jobs, dict(prepare="reader", work="writer", look="reader"))
        self.assertEqual(self.looks(), dict(fine=1))

    def test_what_an_agent_notices_is_done_too_and_nobody_was_asked(self):
        self.agent("reader", "foreman", PREPARER, json.dumps(prepare.FILL))
        self.agent("writer", "implementation", NOTICER)
        self.turn_on(agent=dict(profile="reader", revision=2, until=shared.core.now() + 10**5, seconds=600))
        self.new()
        self.turn()
        first = self.c.call("run", dict(ticket=self.of("1")["id"]))
        self.assertEqual(first["state"], "completed", first)
        new, = [t for t in self.c.all("ticket") if t.get("noticed_in") == first["id"]]
        self.assertEqual((new["title"], new["state"], new["authorized"]), ("Phone number is missing", "submitted", False))
        self.agent("reader", "foreman", PREPARER, json.dumps(PHONE))
        self.turn_on(agent=dict(profile="reader", revision=3, until=shared.core.now() + 10**5, seconds=600))
        self.turn()
        self.assertEqual(self.c.get("ticket_fill", new["id"], {}).get("state"), "filled",
                         (getattr(self, "error", None), self.c.get("ticket_fill", new["id"]), self.c.need("ticket", new["id"])["source"]))
        done = self.c.call("run", dict(ticket=new["id"]))
        self.assertEqual((done["state"], done["authorized"], done["scope"]), ("completed", False, ["site/about.html"]), done)
        self.assertEqual(([q for q in self.c.all("question") if q["state"] == "pending"], self.looks()), ([], dict(fine=2)))


class Reported(reports.Reports):
    contain = Container.contain

    def test_an_error_report_ends_in_a_finished_fix_and_nobody_was_asked(self):
        self.set()
        signal = [self.report() for _ in range(50)][0]
        for action in ("resolved", "created"):
            self.report(action)
        self.assertEqual((self.tickets(), self.one(signal)["state"]), ([signal["ticket"]], "submitted"))
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True, paused=False))
        self.sync()
        self.c.call("tick", {})
        done = self.one(signal)
        self.assertEqual((done["state"], done["tries"], done["authorized"], done["acceptance"]), ("completed", 1, False, [reports.CLAIM]), done)
        self.assertEqual(self.c.need("attempt", done["last_attempt"])["start"]["origin"], "alert")
        page = subprocess.run(["git", "-C", self.c.need("project", "docs")["mirrors"]["site"], "show", "main:hours.html"],
                              capture_output=True, text=True, check=True).stdout
        self.assertEqual(page, "Friday 9-17\nSaturday 9-13\n")
        self.assertEqual(([q for q in self.c.all("question") if q["state"] == "pending"], len(self.tickets())), ([], 1))


TESTS = (Container, Prepared, Reported)


def load_tests(*_):
    return unittest.TestSuite(case(name) for case in TESTS for name in vars(case) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
