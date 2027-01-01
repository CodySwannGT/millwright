"""The factory's own tickets on the team's issue list, in any of the three trackers."""
import functools
import json
import sys
import unittest
from unittest.mock import patch

import test_ticket_voice as shared
from test_ticket_voice import ASK, FILL, TELL, core, github_app, signals, ticket_start, ticket_voice, work

sys.path.insert(0, str(shared.shared.shared.ROOT / "engine"))
try:
    import ticket_issue
    import ticket_notice
finally:
    sys.path.pop(0)

FOUND = dict(title="Phone number is missing", problem="The contact page has no phone number.\nAsk @kim about `tel_link`.", where="site/about.html")


class Case(shared.Case):
    """A project with one list, in Linear unless a class below says otherwise."""
    KEY, begins = "1", "Todo"
    OPEN = dict(TELL, open=dict(private_lists=["tracker"]))

    def setUp(self):
        super().setUp()
        self.visible, self.made, self.quiet = "private", [], None
        self.turn_on(tell=self.OPEN)
        self.new(self.KEY)
        self.work = self.of(self.KEY)

    def issue(self, key, status=None, **fields):
        super().issue(key, status, **fields)
        self.rows[key]["at"] = f"2026-01-01T{self.clock // 3600:02}:{self.clock // 60 % 60:02}:{self.clock % 60:02}Z"

    def reply(self, c, r, path, body=None, key=None, method=None):
        fresh = (path.endswith("/issues") and "title" in (body or {}) or path == "/rest/api/3/issue"
                 or "issueCreate" in str((body or {}).get("query")))
        if path == "/repos/team/project" and body is None:
            return dict(private=self.visible != "public", visibility=self.visible)
        if method == "PATCH":
            self.sent.append((path, body, method))
            self.issue(path.rpartition("/")[2], closed=body["state"] == "closed")
            return {}
        if not fresh:
            found = super().reply(c, r, path, body, key, method)
            if self.provider == "linear" and "defaultIssueState" in str((body or {}).get("query")):
                found["data"]["team"]["defaultIssueState"] = dict(name="Todo" if self.begins == "Triage" else self.begins)
                for node in found["data"]["team"]["issues"]["nodes"]:
                    node["state"]["type"] = "triage" if node["state"]["name"] == "Triage" else node["state"]["type"]
            return found
        if self.quiet == "refused":
            raise core.Error("http_422")
        if self.quiet == "busy":
            raise core.Error("http_429")
        if self.quiet != "gone":
            given = body["variables"]["input"] if self.provider == "linear" else body.get("fields", body)
            text = given.get("description", given.get("body"))
            name = ("SHOP-" if self.provider == "jira" else "") + str(50 + len(self.made))
            self.made.append(name)
            # The account of the factory is a stranger to GitHub.
            self.issue(name, title=given.get("title", given.get("summary")), status=self.begins, **{
                "body": signals.plain(text) if self.provider == "jira" else text}, **({"who": "NONE", "login": "factory[bot]"} if self.provider == "github" else {}))
        if self.quiet:
            raise core.Error("unavailable")
        return dict(data=dict(issueCreate=dict(success=True, issue=dict(id=name)))) if self.provider == "linear" else (
            dict(id="9" + name, number=int(name)) if self.provider == "github" else dict(id="9" + name, key=name))

    def notice(self, **fields):
        before = {t["id"] for t in self.c.all("ticket")}
        ticket_notice._submit(self.c, self.c.need("ticket", self.work["id"]), dict(FOUND, **fields))
        self.offset += 5
        found, = [t for t in self.c.all("ticket") if t["id"] not in before]
        return found

    def now(self, t):
        return self.c.need("ticket", t["id"])

    def open(self, t):
        """Open its issue and read the list again."""
        self.speak()
        self.sync()
        self.assertEqual(self.now(t).get("external"), "tracker/" + self.made[-1])
        return self.made[-1]

    def whole(self):
        """One ticket, one issue, and a question on it. The same in every tracker."""
        t, count = self.notice(), len(self.c.all("ticket"))
        told = ticket_start.text(t), work.blockers(self.c, t)
        for _ in range(3):
            self.speak()
        key = self.open(t)
        self.assertIsNone(self.c.need("ticket_voice", t["id"])["problem"])
        row, same = self.rows[key], self.now(t)
        self.assertEqual((self.made, len(self.c.all("ticket"))), ([key], count))
        self.assertEqual((row["title"], same["title"]), (FOUND["title"], FOUND["title"]))
        for part in ("The contact page has no phone number.\n", "Where: site/about.html", "An agent noticed this while it worked on ", "close this issue", "@\u200bkim"):
            self.assertIn(part, row["body"])
        self.assertNotIn("Check first", row["body"])
        # It starts as it would have without the issue, and no agent has to read it again for that.
        self.assertEqual((ticket_start.text(same), work.blockers(self.c, same), ticket_start.origin(self.c, same)), (*told, "agent"))
        self.assertEqual((same["version"], same["authorized"], same["source_changed"]), (t.get("version", 0), False, False))
        # What it needs from a person stands on it, and the answer counts.
        rest = {k: FILL[k] for k in ("scope", "acceptance", "verification")}  # Its purpose is known already.
        self.answers = [dict(fill=rest), dict(fill={}, ask=[ASK]), dict(fill=rest)]
        for _ in range(3):
            self.turn()
        self.speak()
        self.assertIn(ASK["question"], self.notes[key][0]["text"])
        self.assertIn("Needs input", self.status(key))
        self.note(key, "As recommended")
        self.speak(later=200)
        self.turn()
        self.assertEqual(([q["state"] for q in self.c.all("question")], self.c.need("ticket_fill", t["id"])["state"]), (["answered"], "filled"))
        self.assertEqual(work.blockers(self.c, self.now(t)), [])
        for _ in range(2):
            self.speak(later=1000)
        self.assertEqual((self.made, len(self.notes[key])), ([key], 2))
        return key, t

    def finish(self, t):
        self.c.put("ticket", t["id"], dict(self.now(t), state="completed", attempt=None, cause="it is live"))
        self.c.put("attempt", "last", dict(ticket=t["id"], state="completed", started=core.now(), ended=core.now() + 5, worker="local"))
        self.c.put("ticket", t["id"], dict(self.now(t), last_attempt="last"))

    def no(self, **fields):
        before = self.c.need("ticket_start", "shop2")
        with self.assertRaises(core.Error) as e:
            self.turn_on(**fields)
        self.assertEqual(self.c.need("ticket_start", "shop2"), before)
        return e.exception


class Linear(Case):
    provider_name = "linear"


class Jira(Case):
    provider_name, KEY = "jira", "SHOP-1"


class GitHub(Case):
    provider_name, OPEN = "github", dict(TELL, open=True)


EVERY = (Linear, Jira, GitHub)


def within(*trackers):
    """Run the test once in each of these, from the beginning. Its `self` is the project there."""
    def wrap(test):
        @functools.wraps(test)
        def run(self):
            for tracker in trackers:
                with self.subTest(tracker=tracker.__name__):
                    case = tracker()
                    try:
                        case.setUp()
                        test(case)
                    finally:
                        case.doCleanups()
        return run
    return wrap


class Own(unittest.TestCase):
    @within(*EVERY)
    def test_one_ticket_is_one_issue(self):
        self.whole()

    @within(*EVERY)
    def test_which_tickets_get_one(self):
        rule = dict(tell=self.OPEN)
        t = self.notice()
        self.assertTrue(ticket_issue.missing(t, rule))
        for change in (dict(source="outside"), dict(source="signal", episode="e"), dict(source="assurance")):
            self.assertTrue(ticket_issue.missing(dict(t, **change), rule), change)
        for change in (dict(source="local"), dict(external="tracker/1"), dict(parent="MW-1"), dict(role="foreman"), dict(experiment="e"),
                       dict(state="completed"), dict(state="cancelled"), dict(state="observing"), dict(state="superseded")):
            self.assertFalse(ticket_issue.missing(dict(t, **change), rule), change)
        for tell in (TELL, dict(self.OPEN, open=False)):
            self.turn_on(tell=tell)
            self.speak(later=400)
            self.assertEqual(self.made, [])
        for wrong in ("yes", 1, [], {}, dict(private_lists=[]), dict(private_lists=True), dict(private_lists="tracker"), dict(private_lists=[1]),
                      dict(private_lists=["tracker", "tracker"]), dict(private_lists=["tracker"], all=True)):
            self.assertEqual(self.no(tell=dict(open=wrong)).code, "invalid_tell", wrong)
        self.assertIn("own tickets", self.turn_on(tell=dict(open=self.OPEN["open"]))["effect"])

    @within(*EVERY)
    def test_it_goes_on_the_list_of_the_ticket_it_came_from(self):
        t, route = self.notice(), self.c.need("route", "tracker")
        for name in ("a-first", "z-last"):
            self.c.put("route", name, dict(route, target="team/" + name))
        p = self.c.need("project", "shop2")
        self.c.put("project", p["id"], dict(p, tracker="a-first", trackers=["tracker", "z-last"]))
        self.assertEqual(ticket_issue._list(self.c, t)["id"], "tracker")
        self.assertEqual(ticket_issue._list(self.c, dict(t, noticed_in=None))["id"], "a-first")
        self.c.put("route", "tracker", dict(route, enabled=False))
        self.assertEqual(ticket_issue._list(self.c, t)["id"], "a-first")

    @within(*EVERY)
    def test_the_words_for_people(self):
        t = dict(self.notice(), title="Late fees", value="Late fees", source="outside", instructions="", opened_by=dict(place="team-chat", link="https://chat.example.invalid/1"))
        self.assertTrue(ticket_issue._words(self.c, t).startswith("This was opened from team-chat. https://chat.example.invalid/1 It goes on"))
        t.update(source="signal", episode="e", opened_by=None, value="Checkout fails")
        self.assertTrue(ticket_issue._words(self.c, t).startswith("Checkout fails\n\nAn alert opened this."))
        long = ticket_issue._words(self.c, dict(t, instructions="long words " * 2000))
        self.assertLess(len(long), 4400)
        self.assertIn("The rest is in the factory", long)
        self.assertTrue(long.endswith("close this issue."))

    @within(*EVERY)
    def test_an_answer_that_is_lost_makes_no_second_issue(self):
        self.quiet = "lost"
        t = self.notice()
        self.speak()
        self.quiet = None
        self.assertEqual(self.open(t), self.made[0])
        for _ in range(3):
            self.speak(later=4000)
        self.assertEqual(len(self.made), 1)
        self.assertEqual(self.c.need("effect", self.now(t)["own_issue"])["state"], "delivered")

    @within(*EVERY)
    def test_one_that_never_arrived_is_reported_and_not_sent_again(self):
        self.quiet = "gone"
        t = self.notice()
        self.speak()
        self.quiet = None
        problems = lambda: [(x["ticket"], x["problem"]) for x in ticket_voice.summary(self.c, "shop2")["problems"]]
        self.speak(later=901)
        self.assertEqual(problems(), [(t["id"], "issue_not_seen")])
        self.speak(later=4000)
        self.assertEqual((self.made, self.now(t).get("external")), ([], None))
        # It shows up after all.
        sent, = self.c.all("ticket_issue")
        self.issue("60", title=sent["title"], body=sent["text"] + "\n\nmw-" + sent["id"])
        self.sync()
        self.assertEqual((self.now(t)["external"], problems()), ("tracker/60", []))

    @within(*EVERY)
    def test_what_the_tracker_refused_is_tried_again_later(self):
        for quiet, problem in (("busy", "http_429"), ("refused", "http_422")):
            with self.subTest(quiet):
                t = self.notice(title="Number " + quiet)
                self.quiet = quiet
                self.speak()
                row = self.c.need("ticket_voice", t["id"])
                self.assertEqual((row["problem"], row.get("issue")), (problem, None))
                self.quiet = None
                made = len(self.made)
                self.speak(later=4000)
                self.open(t)
                self.assertEqual((len(self.made), self.c.need("ticket_voice", t["id"])["problem"]), (made + 1, None))

    @within(*EVERY)
    def test_a_text_that_somebody_changed_at_once_counts(self):
        t = self.notice()
        self.c.put("ticket", t["id"], dict(self.now(t), authorized=True))
        self.speak()
        key, = self.made
        self.issue(key, body=self.rows[key]["body"].replace("no phone number", "an old phone number"))
        self.open(t)
        same = self.now(t)
        self.assertEqual((same["authorized"], same["source_changed"], same["version"]), (False, True, t.get("version", 0) + 1))
        self.assertNotEqual(ticket_start.text(same), ticket_start.text(t))

    @within(*EVERY)
    def test_a_title_that_somebody_changed_at_once_counts(self):
        t = self.notice()
        self.c.put("ticket", t["id"], dict(self.now(t), authorized=True))
        self.speak()
        self.issue(self.made[0], title="Leave the number out")
        self.open(t)
        same = self.now(t)
        self.assertEqual((same["title"], same["authorized"], same["source_changed"], same["version"]), ("Leave the number out", False, True, t.get("version", 0) + 1))

    @within(*EVERY)
    def test_signs_that_the_tracker_writes_in_its_own_way_are_no_change(self):
        t = self.notice()
        self.speak()
        key, = self.made
        self.issue(key, body=self.rows[key]["body"].replace("_", "\\_").replace("\n\n", "\n \n") + "\n")
        self.open(t)
        self.assertEqual((self.now(t)["source_changed"], ticket_start.text(self.now(t))), (False, ticket_start.text(t)))
        # A comment changes the time of the issue and not what it asks for.
        self.issue(key)
        self.sync()
        self.assertEqual(ticket_start.text(self.now(t)), ticket_start.text(t))
        self.issue(key, body="Leave the page out")
        self.sync()
        self.assertEqual((self.now(t)["source_changed"], self.now(t)["authorized"]), (True, False))
        self.assertNotEqual(ticket_start.text(self.now(t)), ticket_start.text(t))

    @within(*EVERY)
    def test_a_copy_of_the_mark_is_somebodys_own_issue(self):
        t = self.notice()
        key = self.open(t)
        self.issue("70", body=self.rows[key]["body"], who="customer")
        self.sync()
        copy = self.of("70")
        self.assertNotEqual(copy["id"], t["id"])
        self.assertEqual((copy.get("own_issue"), ticket_start.origin(self.c, copy)), (None, "outside"))
        self.assertEqual(self.now(t)["external"], "tracker/" + key)

    @within(*EVERY)
    def test_a_copy_that_is_read_first_takes_nothing(self):
        t = self.notice()
        self.speak()
        key, = self.made
        self.issue("70", body=self.rows[key]["body"], who="customer")
        self.rows = {k: self.rows[k] for k in ("70", *(k for k in self.rows if k != "70"))}
        self.sync()
        self.assertEqual((self.now(t)["external"], self.of("70").get("own_issue")), ("tracker/" + key, None))

    @within(*EVERY)
    def test_a_mark_from_another_list_or_of_something_never_sent_connects_nothing(self):
        t = self.notice()
        self.speak()
        sent = self.c.all("ticket_issue")[0]
        self.assertEqual(ticket_issue.found(self.c, dict(id="tracker"), *self.made, "mw-" + sent["id"])[0]["id"], t["id"])
        self.assertEqual(ticket_issue.found(self.c, dict(id="other"), *self.made, "mw-" + sent["id"]), (None, None))
        self.c.put("effect", sent["id"], dict(self.c.need("effect", sent["id"]), state="retry"))
        self.assertEqual(ticket_issue.found(self.c, dict(id="tracker"), *self.made, "mw-" + sent["id"]), (None, None))

    @within(*EVERY)
    def test_a_person_can_say_not_now_and_stop_it(self):
        self.turn_on(tell=self.OPEN, hold=["Later"])
        t = self.notice()
        key = self.open(t)
        self.issue(key, status="Later")
        self.sync()
        self.assertIn("on_hold", work.blockers(self.c, self.now(t)))
        self.issue(key, status="Canceled", closed=True)
        self.sync()
        self.assertIn("external_closed", work.blockers(self.c, self.now(t)))

    @within(Linear, Jira)  # On GitHub a new issue has no label.
    def test_where_every_new_issue_begins_is_nobodys_not_now(self):
        self.begins = "Backlog"
        self.turn_on(tell=self.OPEN, hold=["Backlog", "Later"])
        t = self.notice()
        waits = lambda: "on_hold" in work.blockers(self.c, self.now(t))
        key = self.open(t)
        self.issue(key)  # A comment.
        self.sync()
        self.assertFalse(waits())
        # The factory moves it, and back to where it was.
        rest = {k: FILL[k] for k in ("scope", "acceptance", "verification")}
        self.answers = [dict(fill=rest), dict(fill={}, ask=[ASK]), dict(fill=rest)]
        for _ in range(2):
            self.turn()
        self.losing(self.OPEN["person"])
        self.speak(later=400)
        self.assertEqual(self.status(key), self.OPEN["person"])
        self.note(key, "As recommended")
        self.losing("Backlog")
        self.speak(later=400)
        self.assertEqual((self.status(key), waits()), ("Backlog", False))
        self.turn()
        self.speak(later=4000)  # It waits longer after each answer that was lost.
        self.c.call("claim", dict(ticket=t["id"]))
        self.speak(later=200)
        self.assertEqual(self.status(key), self.OPEN["working"])
        # Now somebody moves it there, and the factory has not read the list in between.
        for status, held in (("Backlog", True), ("Todo", False), ("Backlog", True)):
            self.issue(key, status=status)
            self.sync()
            self.assertEqual((waits(), self.status(key)), (held, status))
            self.speak()
            self.assertEqual(self.status(key) == "Backlog", held)

    @within(Linear, Jira)
    def test_somebody_moves_it_there_between_two_reads(self):
        self.begins = "Backlog"
        self.turn_on(tell=self.OPEN, hold=["Backlog"])
        t = self.notice()
        key = self.open(t)
        go = lambda ticket, name: ticket_voice._move(self.c, self.now(ticket), self.c.need("route", "tracker"), ticket_start.link(self.c, self.now(ticket))["external"].split("/")[1], name, ["backlog"])
        with patch.object(signals, "http", side_effect=self.reply):
            self.assertTrue(go(t, self.OPEN["working"]))
            self.assertEqual(self.status(key), self.OPEN["working"])
            self.issue(key, status="Backlog")
            self.assertFalse(go(t, self.OPEN["person"]))
            # Where the factory put a ticket of the team, a hold that the owner named later counts.
            self.issue(self.KEY, status="Backlog")
            ticket_voice._save(self.c, self.work, status="Backlog")
            self.assertFalse(go(self.work, self.OPEN["person"]))
        self.assertEqual((self.status(key), self.status(self.KEY)), ("Backlog", "Backlog"))

    @within(Linear)
    def test_triage_is_where_linear_puts_what_an_app_opens(self):
        self.begins = "Triage"
        self.turn_on(tell=self.OPEN, hold=["Triage"])
        t = self.notice()
        key = self.open(t)
        self.assertNotIn("on_hold", work.blockers(self.c, self.now(t)))
        for status, held in (("Todo", False), ("Triage", True)):
            self.issue(key, status=status)
            self.sync()
            self.assertEqual("on_hold" in work.blockers(self.c, self.now(t)), held)

    @within(*EVERY)
    def test_a_hold_before_the_first_read_counts(self):
        self.turn_on(tell=self.OPEN, hold=["Later"])
        t = self.notice()
        self.speak()
        self.issue(self.made[-1], status="Later")
        self.sync()
        # Jira does not say where new issues begin. There it counts once it is moved there after that.
        self.assertEqual("on_hold" in work.blockers(self.c, self.now(t)), self.provider != "jira")

    @within(*EVERY)
    def test_a_title_that_may_hold_a_key_is_not_sent(self):
        t = self.notice()
        self.c.put("ticket", t["id"], dict(self.now(t), title="Use pass" "word: swordfish"))
        self.speak()
        self.assertEqual((self.made, self.c.need("ticket_voice", t["id"])["problem"]), ([], "sensitive"))

    @within(*EVERY)
    def test_a_connection_that_may_only_read_is_reported(self):
        t = self.notice()
        self.c.put("route", "tracker", dict(self.c.need("route", "tracker"), actions=["sync"]))
        self.speak()
        self.assertEqual((self.made, self.c.need("ticket_voice", t["id"])["problem"]), ([], "tracker_read_only"))

    # Linear and Jira do not say who can read a list.
    @within(Linear, Jira)
    def test_the_owner_says_who_can_read_a_list(self):
        name, route = self.provider.title(), self.c.need("route", "tracker")
        found = self.no(tell=dict(TELL, open=True))
        self.assertEqual(found.code, "list_not_named")
        self.assertIn('"open":{"private_lists":["tracker"]}', str(found))
        self.assertEqual(self.no(tell=dict(open=dict(private_lists=["tracker", "other"]))).code, "unknown_list")
        said = self.turn_on(tell=self.OPEN)["effect"]
        for part in ("security holes", f"{name} does not say who can read a list", "With this yes you say", f"can read tracker ({route['target']})"):
            self.assertIn(part, said)
        self.assertNotIn("security holes", self.turn_on(tell=TELL)["effect"])
        # It stays in the journal who said so and when.
        self.turn_on(tell=self.OPEN)
        actor, at, data = self.c.db.execute("select actor,at,data from events where kind='ticket_start' order by seq desc limit 1").fetchone()
        self.assertEqual((actor, json.loads(data)["body"]["tell"]["open"]), ("owner", dict(private_lists=["tracker"])))
        self.assertGreater(at, 0)

    @within(Linear, Jira)
    def test_a_list_that_came_later_is_not_covered(self):
        self.c.put("route", "later", dict(self.c.need("route", "tracker"), target="LATER"))
        p = self.c.need("project", "shop2")
        self.c.put("project", p["id"], dict(p, tracker="later", trackers=["tracker"]))
        t = self.notice()
        with patch.object(ticket_issue.ticket_start, "link", return_value={}):  # Nothing ties it to the older list.
            self.assertEqual(ticket_issue._list(self.c, t)["id"], "later")
            with self.assertRaises(core.Error) as e:
                ticket_issue.open_one(self.c, t)
        self.assertEqual((e.exception.code, self.made, self.c.all("ticket_issue")), ("list_not_named", [], []))
        shown = self.c.call("start.show", dict(project="shop2"))["warnings"]
        self.assertEqual([w["routes"] for w in shown if w["code"] == "list_not_named"], [["later"]])
        # A limit can still be changed without a word about the list.
        plan = self.turn_on(limits=dict(day_tickets=3))
        self.assertIn("list_not_named", [w["code"] for w in plan["warnings"]])
        self.assertEqual(self.no(tell=self.OPEN).code, "list_not_named")
        self.turn_on(tell=dict(TELL, open=dict(private_lists=["tracker", "later"])))
        self.assertNotIn("list_not_named", [w["code"] for w in self.c.call("start.show", dict(project="shop2"))["warnings"]])

    @within(GitHub)
    def test_it_names_the_other_issue_and_is_closed_when_it_is_done(self):
        key, t = self.whole()
        self.assertIn("while it worked on #1.", self.rows[key]["body"])
        self.finish(t)
        self.finish(self.work)
        for _ in range(3):
            self.speak(later=400)
        closed = [path for path, body, method in self.sent if method == "PATCH"]
        self.assertEqual((closed, self.status(key)), ([f"/repos/team/project/issues/{key}"], ["Done"]))
        self.assertTrue(self.now(t)["external_closed"])

    @within(GitHub)
    def test_one_that_somebody_closed_is_not_closed_again(self):
        t = self.notice()
        key = self.open(t)
        self.finish(t)
        self.issue(key, closed=True)
        self.speak(later=400)
        self.assertEqual(([method for _, _, method in self.sent if method == "PATCH"], self.status(key)), ([], ["Done"]))

    @within(GitHub)
    def test_only_a_private_list_gets_one(self):
        """GitHub says private of an internal one too, and a whole company can read that."""
        for answer in ("public", "internal", None):
            self.visible = answer
            t = self.notice(title=f"Hole {answer}")
            self.speak()
            self.assertEqual((self.made, self.c.need("ticket_voice", t["id"])["problem"]), ([], "list_not_private"))
        # GitHub says it itself, so nobody has to, and nobody can say otherwise.
        self.assertEqual(self.no(tell=dict(open=dict(private_lists=["tracker"]))).code, "unknown_list")


class App(shared.App):
    def refused(self, path, body=None, method=None):
        with self.assertRaises(core.Error) as e:
            signals.http(self.store, self.route, path, body, method=method)
        self.assertEqual(e.exception.code, "github_denied")

    def test_what_a_github_app_may_send_for_this(self):
        base, saved = "/repos/team/project", {
            ("source", core.digest(["shop", "gh/7"])): dict(ticket="MW-1"), ("source", core.digest(["shop", "gh/8"])): dict(ticket="MW-2"),
            ("ticket", "MW-1"): dict(state="completed", own_issue="e"), ("ticket", "MW-2"): dict(state="completed")}

        class C:
            get = lambda _, kind, key, other=None: saved.get((kind, key), other)
        self.store = C()
        signals.http(self.store, self.route, base)
        ticket_issue.close(self.store, self.route, "7")
        self.assertEqual(self.sent, [("GET", "", dict(issues="read"), None), ("PATCH", "/issues/7", dict(issues="write"), ticket_issue.CLOSED)])
        self.refused(base + "/issues/8", ticket_issue.CLOSED, "PATCH")  # Somebody else opened it.
        self.refused(base + "/issues/9", ticket_issue.CLOSED, "PATCH")
        self.refused(base + "/issues/7", dict(title="Other"), "PATCH")
        self.refused(base + "/issues/7/comments", ticket_issue.CLOSED, "PATCH")
        self.refused(base, dict(private=False))
        self.refused(base, method="DELETE")
        saved[("ticket", "MW-1")] = dict(state="implementing", own_issue="e")
        self.refused(base + "/issues/7", ticket_issue.CLOSED, "PATCH")
        self.app["actions"] = ["sync"]
        self.refused(base)
        self.assertEqual(len(self.sent), 2)


def load_tests(*_):
    """App has the tests of its parent too. They run where they are written."""
    return unittest.TestSuite(case(name) for case in (Own, App) for name in vars(case) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
