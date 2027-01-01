"""Learn from a project's tickets, pull requests and work that left no change. Offline, synthetic projects."""
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from helper import ROOT
from test_control import git
import test_intake as shared
from test_intake import core, intake, intake_words, WRONG

sys.path.insert(0, str(ROOT / "engine"))
try:
    import intake_past
    import known
finally:
    sys.path.pop(0)


class Names(unittest.TestCase):
    def test_numbers_of_tickets_and_pull_requests_are_found_in_every_common_form(self):
        for text, found in (
                ("Charge late (#12)", ["#12"]), ("Merge pull request #7 from a/late", ["#7"]), ("PORTAL-31: charge late", ["PORTAL-31"]),
                ("See !34 and example/app#5", ["!34", "example/app#5"]), ("Charge late\n\nCloses #9.\nRefs #9, #10", ["#9", "#10"]),
                ("Read UTF-8, SHA-256 and ISO-8601", []), ("Set &#123; and a colour #ff0000", []), ("Use PORT-1.2 and v1#3", []), ("No #0", [])):
            self.assertEqual(intake_past.numbers(text), found, text)
        self.assertEqual(len(intake_past.numbers(" ".join(f"#{n}" for n in range(1, 50)))), 10)

    def test_long_messages_take_no_time(self):
        for text in ("A" * 200000, "a/" * 100000, "#" * 200000, "A-" * 100000):
            began = time.monotonic()
            intake_past.numbers(text)
            self.assertLess(time.monotonic() - began, 2, text[:4])


class Case(shared.Case):
    def setUp(self):
        super().setUp()
        self.offset, real = 0, time.time
        self.enterContext(patch("time.time", side_effect=lambda: real() + self.offset))

    def files(self, r):
        root = Path(r["output"])
        return {str(f.relative_to(root)): f.read_text() for f in root.rglob("*") if f.is_file()}

    def finished(self, message, older=False, **files):
        for name, text in files.items():
            (self.src / name).write_text(text)
        git(self.src, "add", ".")
        self.minutes = getattr(self, "minutes", 0) + 1
        with patch.dict(os.environ, GIT_COMMITTER_DATE=f"2026-01-01T00:{60 - self.minutes}:00Z" if older else ""):
            git(self.src, "commit", "-qm", message)
        self.refresh()
        self.done.append(git(self.src, "rev-parse", "HEAD"))

    def repaired(self, session="s1", **kw):
        r = self.graded(session, WRONG)
        return r, self.files(self.call("repair", round=r["id"], output=self.out()))

    def finish(self, r, **kw):
        return self.call("finish", round=r["id"], expected=self.c.need("intake_round", r["id"])["rev"], ready=False, **kw)


class Past(Case):
    def test_the_repair_folder_says_where_the_past_is(self):
        git(self.src, "remote", "add", "origin", "https://hidden-name:pw@example.invalid/clinic/app.git")
        self.c.call("integrations.configure", dict(project="p", id="desk", provider="linear", origin="https://example.invalid",
                                                   consent=True, hosted=True, target="CLINIC", actions=["sync"]))
        self.finished("Charge late cancellations (#12)", a="1")
        self.finished("Waive the fee for Medicaid\n\nCloses CLINIC-4, discussed in !7", b="1")
        self.finished("Tidy", c="1")
        self.finished("Newest (#20)", d="1")
        self.finished("Older and brought in later (#2)", older=True, e="1")
        self.tasks(6, 7, 9)  # The last one is not tried yet, and nothing marks it.
        _, files = self.repaired()
        guide, past = files["README.md"], json.loads(files["past.json"])
        for words in ("- `src`: example.invalid/clinic/app\n", "- Issues: linear, CLINIC\n", "pull requests and their reviews", "`not_read`"):
            self.assertIn(words, guide)
        self.assertNotIn("hidden-name", guide + files["past.json"])
        # The tasks that the session tried come first, then the newest. What names nothing is left out.
        self.assertEqual([(row["title"], row["names"], row.get("task")) for row in past["changes"]], [
            ("Waive the fee for Medicaid", ["CLINIC-4", "!7"], "t7"), ("Charge late cancellations (#12)", ["#12"], "t6"), ("Newest (#20)", ["#20"], None), ("Older and brought in later (#2)", ["#2"], None)])
        self.assertEqual((past["named"], past["looked_through"]), (4, int(git(self.src, "rev-list", "--count", "main"))))
        self.assertEqual(past["issues"], [dict(id="desk", provider="linear", where="CLINIC")])
        # Whoever chooses finished work gets the same list. Asking changes nothing.
        before = self.c.db.total_changes
        view = self.call("past", project="p")
        self.assertEqual(([row["commit"] for row in view["changes"]], self.c.db.total_changes), ([self.done[9], self.done[7], self.done[6], self.done[10]], before))

    def test_an_address_never_holds_a_credential_and_may_be_missing(self):
        for origin, seen in (("git@example.invalid:clinic/app.git", "example.invalid/clinic/app"), ("ssh://git@example.invalid/clinic/app", "example.invalid/clinic/app"),
                             ("https://example.invalid/clinic/app?key=abc", "example.invalid/clinic/app"), ("https://[bad/x", None),
                             (str(self.root / "nowhere"), None), (str(self.src), None), ("https://example.invalid/a b\n- `x`: y", None)):
            git(self.src, "config", "remote.origin.url", origin)
            self.assertEqual(intake_past.address(self.project()["mirrors"]["src"]), seen, origin)

    def test_a_key_in_a_commit_title_goes_no_further(self):
        leaked = "gh" + "p_" + "a1B2" * 9
        self.finished(f"Use {leaked} (#3)", a="1")
        self.tasks(6, 0)
        _, files = self.repaired()
        self.assertEqual(json.loads(files["past.json"])["changes"][0]["title"], "")
        self.assertNotIn(leaked, "".join(files.values()))

    def test_the_report_says_what_was_read_and_what_was_not(self):
        self.tasks(0, 1, 2, 3)
        r, _ = self.repaired()
        view = self.finish(r, read=["Merged pull requests of src"], not_read=[
            dict(place="Support mailbox", why="No access"), dict(place="Meeting notes", why="Nobody said where they are")])
        self.assertEqual(view["past"], dict(read=[dict(place="Merged pull requests of src", round=1)], not_read=[
            dict(place="Support mailbox", why="No access", round=1), dict(place="Meeting notes", why="Nobody said where they are", round=1)]))
        # What a later session says about the same place counts. What it adds of its own does not cost its report.
        r, _ = self.repaired("s2")
        path = self.root / "report.json"
        path.write_text(json.dumps(dict(ready=False, read=["support mailbox"], not_read=[dict(place="Meeting notes", why="Still not said", note="hm")])))
        view = self.call("finish", round=r["id"], expected=self.c.need("intake_round", r["id"])["rev"], report=str(path))
        self.assertEqual(view["ignored"], ["not_read.note"])
        self.assertEqual(([x["place"] for x in view["past"]["read"]], [x["place"] for x in view["past"]["not_read"]]),
                         (["Merged pull requests of src", "support mailbox"], ["Meeting notes"]))

    def test_a_page_may_rest_on_what_somebody_said_in_a_review(self):
        self.tasks(0, 1)
        r, _ = self.repaired()
        said = dict(kind="said", ref="pull request 14\nof app")
        for wrong, code in ((dict(said, ref="password: " + shared.FAKE), "credential_text"), (dict(said, ref=7), "invalid_source"), (dict(said, repo="src"), "invalid_source"),
                            (dict(kind="link", ref="host/pull-14.md"), "invalid_source")):
            with self.code(code):
                self.finish(r, files=[self.page(sources=[wrong])])
        view = self.finish(r, files=[self.page(sources=[said])], questions=[self.ask()])
        self.assertEqual((view["files"]["src/docs/rules.md"]["changed_sources"], self.c.need("intake", "p")["files"]["src/docs/rules.md"]["sources"]),
                         ([], [dict(kind="said", ref="pull request 14 of app")]))
        # It is no proof that settles an important question.
        self.more(z="1"), self.more(w="1")
        r, _ = self.repaired("s2")
        self.assertEqual(self.finish(r, questions=[dict(id="waiver", withdraw="The review says so", sources=[said])])["set_aside"], [dict(id="waiver", why="source_required")])

    def test_a_line_that_does_not_exist_is_named(self):
        """A real session cited line 1 of an empty file. The name of the file alone did not say what was wrong."""
        self.tasks(0, 1)
        r, _ = self.repaired()
        with self.assertRaises(core.Error) as caught:
            self.finish(r, files=[self.page(sources=[dict(kind="source", repo="src", path="README.md", line=999)])])
        self.assertEqual((caught.exception.code, caught.exception.message), ("evidence_missing", "README.md has no line 999."))

    def test_wrong_lists_of_places_are_refused(self):
        self.tasks(0, 1)
        r, _ = self.repaired()
        for wrong in (dict(read="all"), dict(read=["x"] * 41), dict(read=[7]), dict(not_read=["x"]), dict(not_read=[dict(place="x")]), dict(read=["password: " + shared.FAKE])):
            with self.assertRaises(core.Error, msg=str(wrong)):
                self.finish(r, **wrong)

    def test_it_is_asked_once_where_else_people_keep_what_they_know(self):
        self.tasks(0, 1, 2, 3)
        r, files = self.repaired()
        self.assertIn("`elsewhere`", files["README.md"])
        self.finish(r, questions=[self.ask("elsewhere", "medium", ask="Where else do people write about this project?")])
        self.reply("elsewhere", "In the channel clinic-app")
        _, files = self.repaired("s2")
        self.assertNotIn(intake_words.ELSEWHERE, files["README.md"])
        self.assertIn("In the channel clinic-app", files["README.md"])

    def test_a_request_for_access_is_set_up_before_the_next_round(self):
        self.tasks(0, 1, 2, 3)
        r, _ = self.repaired()
        logs = self.ask("payment-logs", "medium", kind="access", ask="May I read the payment logs of the last month?", matters="I could not tell why refunds fail")
        view = self.finish(r, questions=[logs, self.ask("runner", "low", kind="tool", ask="Who can set up a place to try a release?"), self.ask("other", "low")])
        self.assertEqual({q["key"]: q.get("kind") for q in view["questions"]["list"]}, {"payment-logs": "access", "runner": "tool", "other": None})
        self.assertNotIn("arrange", self.steps())
        self.assertIn("May I read the payment logs", self.call("sheet", project="p")["csv"])
        self.reply("other", "Yes")
        self.assertNotIn("arrange", self.steps())
        self.reply("payment-logs", "Yes, read only. Ask the operator for the account")
        step, = [row for row in self.status()["next"] if row["do"] == "arrange"]
        self.assertEqual((step["owner"], step["questions"]), ("agent", ["payment-logs"]))
        # It is said to the next session, and to nobody who works on tickets.
        self.assertEqual([f["key"] for kind, f in known.facts(self.c, "p") if kind == "intake_question"], ["other"])
        self.offset += 5
        self.assertIn("Ask the operator for the account", self.files(self.begin("s2"))["README.md"])
        self.assertNotIn("arrange", self.steps())

    def test_a_question_keeps_what_it_asks_for(self):
        self.tasks(0, 1, 2, 3)
        r, _ = self.repaired()
        self.finish(r, questions=[self.ask("logs", "medium", kind="access")])
        r, _ = self.repaired("s2")
        with self.code("invalid_question"):
            self.finish(r, questions=[self.ask("logs", "medium", kind="money")])
        kinds = []
        for more in ({}, dict(kind="fact")):
            self.finish(r, questions=[self.ask("logs", "medium", **more)])
            kinds.append(self.c.need("intake_question", intake._key("p", "logs")).get("kind"))
            self.more(x=more.get("kind", "1")), self.more(y=more.get("kind", "1"))
            r, _ = self.repaired("s" + str(3 + len(kinds)))
        self.assertEqual(kinds, ["access", None])


class OtherWork(Case):
    """A release, an alert or a monthly job leaves no change to compare with."""

    def job(self, id="invoices", at=5, **changes):
        return dict(dict(id=id, repo="src", at=self.done[at], did="We ran the export, compared the total with the bank and sent it on.",
                         ask="Send the invoices for November."), **changes)

    def choose(self, *rows):
        return self.call("tasks", project="p", session="picker", tasks=list(rows), expected=self.c.get("intake", "p", {}).get("rev", 0))

    def test_work_without_a_change_is_tried_and_compared_in_words(self):
        self.finished("Export invoices (#8)", a="1")
        self.choose(self.job(at=6), self.job("release", at=6, did="Tag, wait for the checks, publish.", ask="Release what is on main."))
        r = self.begin("s1")
        files = self.files(r)
        self.assertIn("project/part5.py", files)  # The project as it was when the work was done.
        self.assertIn("Send the invoices for November.", files["README.md"])
        self.assertNotIn("compared the total", "".join(files.values()))
        self.attempt(r, summary="Run the export and send it.", guesses=["Nobody checks the total"])
        r = self.attempt(self.begin("s1"), summary="Tag it.")
        rows = {row["id"]: row for row in json.loads(self.files(self.call("compare", round=r["id"], output=self.out()))["tasks.json"])}
        self.assertEqual((rows["invoices"]["did"], rows["invoices"]["attempt"]["guesses"]), (self.job()["did"], ["Nobody checks the total"]))
        r = self.call("grade", round=r["id"], expected=r["rev"], session="grader", results=[
            dict(task=t, result="done", wrong=WRONG if t == "invoices" else []) for t in self.assigned(r)])
        past = json.loads(self.files(self.call("repair", round=r["id"], output=self.out()))["past.json"])
        self.assertEqual([(row["names"], "task" in row) for row in past["changes"]], [(["#8"], False)])  # That change was not the work.
        self.assertEqual(self.finish(r)["rounds"][0]["results"][0]["wrong"], 1)

    def test_it_stands_beside_the_change_at_the_same_commit(self):
        self.tasks(4)
        self.assertEqual(self.choose(self.job(), self.job("other", did="Something else."))["tasks"]["chosen"], 3)
        self.tasks(5)
        self.assertEqual(self.choose(self.job("third", at=4, did="And this."))["tasks"]["chosen"], 5)
        for wrong, code in ((self.job("again"), "duplicate_task"), (self.job("spaced", did=self.job()["did"].upper().replace(" ", "  ")), "duplicate_task"),
                            (self.job("both", done=self.done[3]), "invalid_intake"), (dict(id="half", repo="src", ask="x", at=self.done[3]), "invalid_intake"),
                            (dict(id="none", repo="src", ask="x"), "invalid_intake"), (self.job("gone", at=0) | dict(at="0" * 40), "unknown_revision"),
                            (self.job("key", did="password: " + shared.FAKE), "credential_text")):
            with self.code(code):
                self.choose(wrong)

    def test_only_work_after_the_last_pages_counts_as_new(self):
        self.choose(self.job(), self.job("b", did="B."))
        self.round("s1", WRONG, files=[self.page()])
        self.choose(self.job("old", did="Old."))
        self.commit(new="1")
        self.done.append(git(self.src, "rev-parse", "HEAD"))
        self.choose(self.job("fresh", at=-1, did="Fresh."))
        r = self.begin("s2")
        self.assertEqual((r["new_work"], sorted(self.assigned(r))), (1, ["fresh", "old"]))


if __name__ == "__main__":
    unittest.main()
