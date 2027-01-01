"""A tracker may update the effective queue only from a complete snapshot."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT

sys.path.insert(0, str(ROOT / "engine"))
import agents
import core
import delivery_checks
import signals


def linear(nodes, more=False, cursor=None):
    info = dict(hasNextPage=more, endCursor=cursor)
    return dict(data=dict(team=dict(issues=dict(nodes=nodes, pageInfo=info))))


class Pages(unittest.TestCase):
    def setUp(self):
        d = self.enterContext(tempfile.TemporaryDirectory())
        self.c = core.Context(Path(d) / "home", core.uid(), True)
        self.addCleanup(self.c.close)
        self.c.call("project.create", dict(id="shop"))
        self.issue = dict(id="1", updatedAt="2026-01-01", title="Record a booking",
                          state=dict(type="started"), priority=1)

    def register(self, provider):
        target = "team/project" if provider == "github" else "team"
        self.c.call("integrations.configure", dict(project="shop", id="tracker", provider=provider,
                    origin="https://example.invalid", target=target, consent=True, hosted=True, actions=["sync"]))

    def sync(self, *pages):
        with patch.object(signals, "http", side_effect=pages) as transport:
            result = self.c.call("integrations.sync", dict(id="tracker"))
            self.assertEqual(transport.call_count, len(pages))
            return result

    def test_ambiguous_end_cannot_commit_a_partial_snapshot(self):
        self.register("linear")
        self.assertTrue(self.sync(linear([self.issue]))["complete"])
        prior = self.c.all("ticket")
        new = dict(self.issue, id="2", title="Unconfirmed booking")
        for page in [linear([new], None), linear([new], 0), linear({}), linear(""), linear([None]),
                     linear([dict(new, state=dict(type=None))])]:
            with self.subTest(page=page):
                result = self.sync(page)
                self.assertFalse(result["complete"])
                self.assertEqual(self.c.all("ticket"), prior)
                self.assertEqual(len(self.c.all("source")), 1)
        self.assertEqual(self.sync(linear([self.issue], True, "next"), linear([new]))["count"], 2)
        self.assertEqual(len(self.c.all("ticket")), 2)

    def test_one_title_stops_no_other_ticket(self):
        self.register("linear")
        token = "sk" + "-" + "a1" * 20
        titles = ["Offer a risk-free trial", "Fix the task-list", "Rotate " + token, "Reset password: the link is broken", "Record a visit"]
        rows = [dict(self.issue, id=str(n), title=title) for n, title in enumerate(titles)]
        self.assertTrue(self.sync(linear(rows))["complete"])
        found = {t["external"].rsplit("/", 1)[1]: t["title"] for t in self.c.all("ticket")}
        self.assertEqual([found[k] for k in "014"], [titles[0], titles[1], titles[4]])
        for key in "23":
            self.assertRegex(found[key], r"^\[title left out, it seems to hold a credential [0-9a-f]{12}\]$")
        self.assertNotIn(token, str(self.c.all("ticket")) + str([tuple(r) for r in self.c.db.execute("SELECT data FROM events")]))
        # Another title is another text, also when both are left out.
        self.assertTrue(self.sync(linear([dict(row, title=row["title"] + " again", updatedAt="2026-01-02") for row in rows]))["complete"])
        self.assertTrue(all(t["source_changed"] for t in self.c.all("ticket")))

    def test_a_note_for_a_title_gives_way_to_the_real_one(self):
        self.register("linear")
        secret, day = "password=" + "x" * 9, iter(range(2, 29))

        def title(text, **more):
            row = dict(self.issue, title=text, updatedAt=f"2026-01-{next(day):02}", **more)
            self.assertTrue(self.sync(linear([row, dict(self.issue, id="2")]))["complete"])
            self.assertEqual(len(self.c.all("ticket")), 2)
            t, = (t for t in self.c.all("ticket") if t["external"] == "tracker/1")
            return t

        for text in (" \t ", "", secret):
            t = title(text)
            self.assertRegex(t["title"], r"^\[(no title|title left out, .*)\]$")
            self.assertEqual(t["value"], t["title"])
        self.assertNotIn(secret, str(t))
        t = title("Record a visit")
        self.assertEqual((t["title"], t["value"]), ("Record a visit", "Record a visit"))
        # From here on the purpose is somebody's own, or the title that the ticket first had. No note replaces it.
        for text in ("Record two visits", " ", secret, "Record three visits"):
            self.assertEqual(title(text)["value"], "Record a visit")

    def test_a_real_title_that_begins_like_a_note_is_a_title(self):
        self.register("linear")
        real = ("[no title] label in empty tabs", "[title left out, it seems to hold a credential 0123456789ab] is shown twice",
                "[title left out, it seems to hold a credential ] is shown twice", "[No title]")
        rows = [dict(self.issue, id=str(n), title=text) for n, text in enumerate(real)]
        self.assertTrue(self.sync(linear(rows))["complete"])
        self.assertTrue(self.sync(linear([dict(row, title="Renamed", updatedAt="2026-01-02") for row in rows]))["complete"])
        self.assertEqual(sorted((t["title"], t["value"]) for t in self.c.all("ticket")), sorted(("Renamed", text) for text in real))

    def test_a_purpose_the_owner_wrote_outlives_the_note(self):
        self.register("linear")
        self.assertTrue(self.sync(linear([dict(self.issue, title=" ")]))["complete"])
        t, = self.c.all("ticket")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(value="Visits are counted")))
        self.assertTrue(self.sync(linear([dict(self.issue, title="Record a visit", updatedAt="2026-01-02")]))["complete"])
        t, = self.c.all("ticket")
        self.assertEqual((t["title"], t["value"]), ("Record a visit", "Visits are counted"))

    def test_a_blank_title_from_an_older_version_stops_nothing(self):
        self.register("linear")
        self.assertTrue(self.sync(linear([self.issue]))["complete"])
        t, = self.c.all("ticket")
        self.c.put("ticket", t["id"], dict(t, title="", authorized=True))
        for _ in range(2):
            self.assertTrue(self.sync(linear([dict(self.issue, title=" ")]))["complete"])
            t, = self.c.all("ticket")
            self.assertEqual((t["title"], t["value"], t["authorized"], t.get("source_changed", False)), ("[no title]", "Record a booking", True, False))

    def test_rules_of_another_version_for_titles_stop_nothing(self):
        """Each version decides which titles it leaves out. An issue that nobody changed is no contradiction because of that."""
        self.register("linear")
        real, clean = "Merge task-" "e2e-tests-for-checkout-page", signals.clean

        def strict(text, **limit):
            core.require("e2e" not in text, "sensitive")
            return clean(text, **limit)
        note, other = signals.LEFT_OUT + core.digest(real)[:12] + "]", dict(self.issue, id="2", title="Another visit")

        def ours():
            return next(t for t in self.c.all("ticket") if t["external"] == "tracker/1")
        for first, second, kept, then in ((strict, clean, note, real), (clean, strict, real, note)):
            for day in ("2026-01-01", "2026-01-02"):  # The issue as it was, and one with a comment since.
                with self.subTest(kept=kept, day=day):
                    for kind in ("ticket", "source"):
                        for x in self.c.all(kind):
                            self.c.delete(kind, x["id"])
                    with patch.object(signals, "clean", first):
                        self.assertTrue(self.sync(linear([dict(self.issue, title=real), other]))["complete"])
                    for t in self.c.all("ticket"):
                        self.c.put("ticket", t["id"], dict(t, authorized=True))
                    self.assertEqual(ours()["title"], kept)
                    with patch.object(signals, "clean", second):
                        for _ in range(2):
                            self.assertTrue(self.sync(linear([dict(self.issue, title=real, updatedAt=day), other]))["complete"])
                            t = ours()
                            # Whoever approved it saw another title. The other ticket keeps its approval.
                            self.assertEqual((t["title"], t["authorized"], t["source_changed"], t["version"]), (then, False, True, 1))
                            self.assertEqual([x["authorized"] for x in self.c.all("ticket") if x["id"] != t["id"]], [True])
                        # Another text for the same state of the issue is still a contradiction, whatever is kept.
                        for text in ("Merge task-" "e2e-tests-for-the-other-page", "Something else", " "):
                            result = self.sync(linear([dict(self.issue, title=text, updatedAt=day), other]))
                            self.assertEqual((result["complete"], result["reason"]), (False, "conflicting_revision"))
                        self.assertEqual(ours(), t)

    def test_two_titles_with_the_same_note_share_no_approval(self):
        """The digest in a note is short enough to find a second title for it."""
        self.register("linear")
        shown = "Delete everything"
        with patch.object(signals, "_note", lambda title: signals.LEFT_OUT + "0" * 12 + "]"):
            for day in ("2026-01-01", "2026-01-02"):  # Also when the title was changed while an older version ran.
                with self.subTest(day=day):
                    for kind in ("ticket", "source"):
                        for x in self.c.all(kind):
                            self.c.delete(kind, x["id"])
                    self.assertTrue(self.sync(linear([dict(self.issue, title="password=" + "x" * 9)]))["complete"])
                    t, = self.c.all("ticket")
                    self.assertTrue(signals.stands_in(t["title"]))
                    self.c.put("ticket", t["id"], dict(t, authorized=True))
                    self.assertTrue(self.sync(linear([dict(self.issue, title=shown, updatedAt=day)]))["complete"])
                    t, = self.c.all("ticket")
                    self.assertEqual((t["title"], t["authorized"], t["source_changed"]), (shown, False, True))

    def test_real_keys_are_caught_and_common_words_are_not(self):
        s = "s" + "k-"
        keys = [s + "a1B2" * 8, s + "proj-" + "a1B2" * 8, s + "ant-api03-" + "a1B2" * 8, s.upper() + "A1B2" * 8, s + "short"]
        for key in keys:
            for text in (key, "Use " + key, "key=" + key, "key:" + key, '"' + key + '"', "(" + key + ")", "`" + key + "`", "a/" + key,
                         "a_" + key, "a-" + key, "a\n" + key, "a," + key):
                with self.subTest(text=text), self.assertRaisesRegex(core.Error, "sensitive"):
                    signals.clean(text)
                if key in keys[:3]:
                    self.assertTrue(delivery_checks.SECRET.search(text.encode()), text)
        glued = [*keys[:3], s + "a1B2" * 5, s + "3f2a9c41" * 4, s + "svcacct-" + "a1B2" * 8, s + "or-v1-" + "a1B2" * 8,
                 s + "aB3_dE-fG7hJ_kL-mN9pQ_rS2tU-vW"]
        for key in glued:
            for before in ("KEY", "key", "ri", "7"):
                with self.subTest(glued=before + key), self.assertRaisesRegex(core.Error, "sensitive"):
                    signals.clean(before + key + " is in the log")
                if len(key) >= 35:
                    found = delivery_checks.SECRET.sub(b"[redacted]", (before + key + " is in the log").encode())
                    self.assertEqual(found, before.encode() + b"[redacted] is in the log")
        for text in ("risk-free", "task-list", "disk-usage", "desk-booking", "Kiosk-mode", "RISK-BASED", "task-project-a", "mask-antialias", "ask-me",
                     "risk-assessment-2026", "risk-assessment-for-new-customers", "task-list-for-release-2026-q1-and-q2",
                     "disk-usage_by_customer_2026", "task-internationalization", "risk-internationalizations",
                     "risk-assessment-framework-2026", "task-e2e-tests-for-checkout-page", "desk-b2b-customers-in-europe",
                     "task-a11y-audit-of-the-menu", "disk-i18n-strings-for-the-shop", "task-listingforallprojects"):  # Letters alone are a word, however long.
            with self.subTest(text=text):
                self.assertEqual(signals.clean("A " + text), "A " + text)
                self.assertFalse(delivery_checks.SECRET.search(text.encode()))

    def test_a_long_name_in_the_source_is_no_private_file(self):
        # Joined at run time: the released program that builds this source still refuses these names when they are written out whole.
        names = ("task-list-item-" "checkbox-container-wrapper", "https://example.invalid/blog/desk-setup-for-" "small-rooms-and-big-teams-2026",
                 "disk-usage-by-customer-" "and-region-report.md", "task-list__item--" "checkedState-of-the-outer-wrapper",
                 "task-" * 60 + "list", "task-e2e-tests-for-the-" "b2b-checkout-page-on-k8s", "/kiosk-with-2nd-screen-" "and-3d-model-for-10-visitors")
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder).resolve() / "page.html"
            for name in names:
                with self.subTest(name=name):
                    page.write_text(f'<a class="{name}">Open</a>')
                    self.assertEqual(list(agents.tree(dict(web=str(page.parent)))), ["web/page.html"])
            page.write_text("KEYs" + "k-" + "a1B2" * 12)
            with self.assertRaises(core.Error) as refused:
                agents.tree(dict(web=str(page.parent)))
            self.assertEqual(refused.exception.code, "private_file")

    def test_missing_or_repeated_cursor_drops_the_entire_snapshot(self):
        self.register("linear")
        first = linear([self.issue], True, "A")
        for cursor in [None, "", "A", 123, True]:
            with self.subTest(cursor=cursor):
                self.assertFalse(self.sync(first, linear([], True, cursor))["complete"])
                self.assertFalse(self.c.all("ticket"))
        self.assertTrue(self.sync(linear([]))["complete"])

    def test_jira_cannot_declare_an_object_to_be_an_empty_page(self):
        self.register("jira")
        for issues in ({}, "", None):
            with self.subTest(issues=issues):
                self.assertFalse(self.sync(dict(issues=issues, isLast=True))["complete"])
        self.assertTrue(self.sync(dict(issues=[], isLast=True))["complete"])

    def test_github_requires_an_issue_state_before_import(self):
        self.register("github")
        issue = dict(number=1, title="Confirm a booking", state=None, updated_at="2026-01-01")
        self.assertFalse(self.sync([issue])["complete"])
        self.assertFalse(self.c.all("ticket"))
        self.assertTrue(self.sync([dict(issue, state="open")])["complete"])
        self.assertEqual(len(self.c.all("ticket")), 1)

    def test_unknown_linear_category_holds_the_previous_queue(self):
        self.register("linear")
        self.assertTrue(self.sync(linear([self.issue]))["complete"])
        old = self.c.all("ticket")
        other = dict(self.issue, id="2", title="Second issue")
        for kind in ("future_state", "Completed", "started "):
            with self.subTest(kind=kind):
                page = linear([dict(self.issue, state={"type": kind}, updatedAt="2026-01-02")])
                result = self.sync(linear([other], True, "second"), page)
                self.assertFalse(result["complete"])
                self.assertEqual(result["reason"], "unsupported_tracker_state")
                self.assertEqual(self.c.all("ticket"), old)
                reasons = self.c.call("explain", {"ticket": old[0]["id"]})["reasons"]
                self.assertIn("tracker_incomplete", reasons)
        for n, kind in enumerate(("triage", "backlog", "unstarted", "started", "completed", "canceled")):
            issue = dict(self.issue, state={"type": kind}, updatedAt=f"2026-02-{n + 1:02d}")
            self.assertTrue(self.sync(linear([issue]))["complete"])
            self.assertEqual(self.c.all("ticket")[0]["external_closed"], kind in ("completed", "canceled"))

    def test_undefined_jira_category_cannot_reopen_work(self):
        self.register("jira")

        def page(key, revision):
            fields = dict(summary="Update invoice", updated=str(revision),
                          status=dict(name="Local alias", statusCategory=dict(key=key)))
            return dict(issues=[dict(key="INV-1", fields=fields)], isLast=True)

        for n, category in enumerate(("new", "indeterminate", "done")):
            self.assertTrue(self.sync(page(category, n))["complete"])
            self.assertEqual(self.c.all("ticket")[0]["external_closed"], category == "done")
        closed = self.c.all("ticket")
        for category in ("undefined", "other", "In progress", "done "):
            with self.subTest(category=category):
                result = self.sync(page(category, 7))
                self.assertFalse(result["complete"])
                self.assertEqual(result["reason"], "unsupported_tracker_state")
                self.assertEqual(self.c.all("ticket"), closed)
        self.assertTrue(self.sync(page("new", 8))["complete"])
        self.assertFalse(self.c.all("ticket")[0]["external_closed"])
