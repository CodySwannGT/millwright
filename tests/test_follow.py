"""The factory follows the repository where a project lives and brings its finished changes there by itself."""
import json
import unittest
from unittest.mock import patch

import test_not_sent as shared
import test_ticket_agent as cases
from test_control import git
from test_ticket_agent import core, work
import delivery
import follow
import publication
import signals
import ticket_voice
import upstream


class Follow(shared.NotSent):
    def setUp(self):
        super().setUp()
        self.connect("fetch", "publish")

    def set(self, *args, **fields):
        return cases.Case.set(self, *args, **fields)

    def agree(self, *keys, **fields):
        """The owner has seen what happens by itself from now on."""
        self.limited(*keys)
        self.spent = False
        return self.set(**fields) if fields else None

    def on(self, key):
        """The branch of this ticket in the project's repository."""
        try:
            return git(self.away, "rev-parse", "agent/" + self.of(key)["id"])
        except Exception:
            return None

    def merge(self, key, how="merge"):
        """Somebody on the team merges the change, by the button they like."""
        git(self.source, "fetch", "-q", str(self.away), "main", "agent/" + self.of(key)["id"])
        tip = git(self.away, "rev-parse", "main")
        git(self.source, "reset", "-q", "--hard", tip)
        if how == "merge":
            git(self.source, "merge", "-q", "--no-ff", "-m", "Merge it", self.on(key))
        elif how == "squash":
            git(self.source, "merge", "-q", "--squash", self.on(key))
            git(self.source, "commit", "-qm", "All of it in one commit")
        else:
            git(self.source, "cherry-pick", self.on(key))
            git(self.source, "commit", "-q", "--amend", "-m", "Another name for it")
        git(self.source, "push", "-q", str(self.away), "HEAD:main")

    def state(self, key):
        t = self.of(key)
        return t["state"], t["cause"]

    def test_nobody_has_to_do_anything_but_merge(self):
        self.agree("1", "2", "3")
        self.developer()
        self.tick(5, later=120)
        for key in "123":
            self.assertEqual(self.state(key), ("suspended", "sent"))
            self.assertEqual(git(self.away, "show", self.on(key) + ":lesson.md"), "Never open on Sunday")
        for key, how in zip("123", ("merge", "squash", "rebase")):
            self.merge(key, how)
            self.tick(1, later=120)
            self.assertEqual(self.state(key), ("completed", "merged"), how)
            # The commit that brought it. A plain merge brings the one that was sent.
            self.assertEqual(self.of(key)["merged"]["commits"]["site"] == self.on(key), how == "merge")
        self.assertEqual(git(self.mirror, "rev-parse", "main"), git(self.away, "rev-parse", "main"))
        self.assertEqual(sorted(self.starts), ["1", "2", "3"])
        self.assertEqual(self.c.all("release"), [])
        self.assertEqual([self.c.need("outbox", self.of(k)["id"])["problem"] for k in "123"], [None] * 3)

    def test_it_is_done_even_when_the_same_lines_changed_again_since(self):
        self.agree("1")
        self.tick(3, later=120)
        self.merge("1", "squash")
        squashed = git(self.away, "rev-parse", "main")
        self.developer("room1.html", "Room 1 is closed again\n")
        self.developer()
        self.tick(1, later=120)
        self.assertEqual(self.state("1"), ("completed", "merged"))
        self.assertEqual(self.of("1")["merged"]["commits"], {"site": squashed})

    def test_a_ticket_that_waits_for_another_one_starts_from_its_merge(self):
        self.agree("1", "2")
        t = self.of("2")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(dependencies=[self.of("1")["id"]])))
        self.tick(4, later=120)
        self.assertEqual((self.starts, self.state("1")), (["1"], ("suspended", "sent")))
        self.assertEqual(work.blockers(self.c, self.of("2")), [self.of("1")["id"] + ":not integrated"])
        self.merge("1", "squash")
        self.tick(3, later=120)
        self.assertEqual((self.starts, self.state("2")), (["1", "2"], ("suspended", "sent")))
        self.assertEqual(git(self.away, "show", self.on("2") + ":room1.html"), "Room 1 is open")

    def test_the_owner_says_how_far_it_goes(self):
        self.limited("1")
        sends, follows = self.c.need("ticket_start", "docs"), dict(project="docs", tickets="everything")
        self.assertEqual(sends["upstream"], "send")
        show = lambda: self.c.call("start.show", dict(project="docs"))["upstream"]
        self.assertEqual((show()["setting"], "why" in show()), ("send", False))
        plan = lambda **more: self.c.call("start.set", dict(follows, expected=self.c.need("ticket_start", "docs")["rev"], **more))
        for said in ("sends each finished change there by itself", "can read that", "own checks run for it"):
            self.assertIn(said, plan()["effect"])
        self.assertIn("takes in by itself", plan(upstream="follow")["effect"])
        self.assertIn("waits until somebody sends it", plan(upstream="follow")["effect"])
        self.assertNotIn("by itself what is merged", plan(upstream=False)["effect"])
        for wrong in ("merge", True, 1, "everything"):
            with self.assertRaises(core.Error) as caught:
                plan(upstream=wrong)
            self.assertEqual(caught.exception.code, "invalid_start", wrong)

        # Somebody who agreed before this existed has not agreed to this.
        self.c.put("ticket_start", "docs", {k: v for k, v in sends.items() if k != "upstream"})
        self.assertIn("nobody has said yes", show()["why"])
        self.spent = False
        self.developer()
        self.tick(4, later=700)
        self.assertEqual((self.state("1"), self.on("1"), git(self.mirror, "rev-parse", "main")), (("suspended", "not_sent"), None, self.before))
        self.assertEqual(self.c.all("fault"), [])
        self.set(upstream="follow")
        self.tick(2, later=700)
        self.assertEqual((self.state("1"), self.on("1")), (("suspended", "not_sent"), None))
        self.assertEqual(git(self.mirror, "rev-parse", "main"), git(self.away, "rev-parse", "main"))
        self.set(upstream="send")
        self.tick(2, later=700)
        self.assertEqual((self.state("1"), self.starts), (("suspended", "sent"), ["1"]))

        # Nothing is offered that the connection does not allow.
        self.connect("fetch")
        with self.assertRaises(core.Error) as caught:
            plan(upstream="send")
        self.assertEqual(caught.exception.code, "no_connection")
        self.assertEqual(self.c.call("start.set", dict(follows, expected=self.c.need("ticket_start", "docs")["rev"]))["setting"]["upstream"], "send")
        self.c.delete("ticket_start", "docs")
        self.assertEqual(self.c.call("start.set", dict(follows, expected=0))["setting"]["upstream"], "follow")
        self.assertNotIn("upstream", self.c.call("start.set", dict(follows, tickets="ask", expected=0))["setting"])
        for rights in (["publish"], []):  # Whoever may not look there cannot see when something was merged.
            self.connect(*rights)
            self.assertNotIn("upstream", self.c.call("start.set", dict(follows, expected=0))["setting"])
            self.assertIn("give that right", follow.summary(self.c, "docs")["why"])
        self.end()
        self.assertNotIn("upstream", self.c.call("start.set", dict(follows, expected=0))["setting"])
        self.assertIsNone(follow.summary(self.c, "docs"))

    def test_a_connection_that_fails_is_asked_less_often_and_named(self):
        self.agree("1")
        asked, real = [], publication.invoke

        def invoke(c, r, *args, **how):
            asked.append(args[0])
            if self.broken:
                raise core.Error("git_remote_error", args[0])
            return real(c, r, *args, **how)
        self.enterContext(patch.object(publication, "invoke", invoke))
        self.broken = True
        looks = lambda: asked.count("ls-remote")
        for later, more in ((0, 1), (30, 0), (40, 1), (100, 0), (210, 1), (1000, 0), (810, 1), (1810, 1)):
            before = looks()
            self.offset += later
            follow._look(self.c, self.c.need("git_remote", "origin"), 60)
            self.assertEqual(looks() - before, more, later)
        row, = self.c.call("health", {})["upstream"]
        self.assertEqual((row["repository"], row["problem"]), ("site", "git_remote_error"))
        self.assertLess(row["since"], row["looked"] - 3000)
        self.assertNotIn("git_remote_error", str(self.c.call("health", {})["alerts"]))
        # A change of the connection is a reason to ask at once.
        self.broken = False
        self.connect("fetch", "publish")
        self.developer()
        follow._look(self.c, self.c.need("git_remote", "origin"), 60)
        self.assertEqual(git(self.mirror, "rev-parse", "main"), git(self.away, "rev-parse", "main"))
        self.assertNotIn("upstream", self.c.call("health", {}))

    def test_nothing_is_looked_at_while_the_factory_rests(self):
        self.agree("1")
        system = self.c.need("system", "instance")
        for autonomous, paused, looks in ((False, False, 0), (True, True, 0), (True, False, 1)):
            with self.subTest(autonomous=autonomous, paused=paused):
                self.c.put("system", "instance", dict(system, autonomous=autonomous, paused=paused))
                follow.schedule(self.c)
                self.assertEqual(len(self.c.all("follow")), looks)

    def test_a_look_that_breaks_off_leaves_nothing_half_done(self):
        self.agree("1")
        self.developer()
        real, said = self.c.call, lambda: self.c.db.execute("select count(*) from events where kind='source.refresh'").fetchone()[0]

        def call(op, args):
            core.require(op != "ontology.index", "index_failed")
            return real(op, args)
        with patch.object(self.c, "call", call):
            follow._look(self.c, self.c.need("git_remote", "origin"), 0)
        self.assertEqual((self.c.need("follow", "origin")["problem"], said(), self.c.all("git_observation")), ("index_failed", 0, []))
        # Its copy has the commits already. The next look still writes down where they came from.
        self.offset += 100
        follow._look(self.c, self.c.need("git_remote", "origin"), 0)
        self.assertEqual((self.c.need("follow", "origin")["problem"], said()), (None, 1))
        self.assertEqual(self.c.all("git_observation")[0]["pin"], git(self.away, "rev-parse", "main"))

    def test_it_says_when_both_sides_have_grown_apart(self):
        with patch.object(upstream, "ends", lambda *_: None):
            self.agree("1")
            self.tick(2)
        self.assertEqual(self.of("1")["state"], "completed")
        mine = git(self.mirror, "rev-parse", "main")
        self.developer()
        self.tick(1, later=700)
        row, = self.c.call("health", {})["upstream"]
        self.assertEqual(row["problem"], "apart")
        self.assertEqual(git(self.mirror, "rev-parse", "main"), mine)  # Nothing is overwritten.

    def test_others_can_write_while_it_waits_for_the_other_machine(self):
        self.agree("1")
        self.tick(1)
        real, free = publication.subprocess.run, []

        def run(args, **how):
            if "ls-remote" in args or "fetch" in args:
                free.append(not self.c.db.in_transaction)
            return real(args, **how)
        self.developer()
        with patch.object(publication.subprocess, "run", run):
            follow._look(self.c, self.c.need("git_remote", "origin"), 0)
        self.assertEqual(free, [True] * 3)  # Two looks and what is new.
        with patch.object(publication.subprocess, "run", side_effect=publication.subprocess.TimeoutExpired("git", 20)):
            self.offset += 100
            follow._look(self.c, self.c.need("git_remote", "origin"), 0)
        self.assertEqual(self.c.need("follow", "origin")["problem"], "git_remote_error")
        self.assertTrue(self.c.db.in_transaction)

    def test_a_connection_that_changes_during_the_look_counts_from_the_next_one(self):
        self.agree("1")
        self.developer()
        real = publication.invoke

        def invoke(c, r, *args, **how):
            done = real(c, r, *args, **how)
            if args[0] == "fetch":
                self.connect("fetch", "publish")
            return done
        with patch.object(publication, "invoke", invoke):
            follow._look(self.c, self.c.need("git_remote", "origin"), 0)
        self.assertEqual((self.c.need("follow", "origin")["problem"], git(self.mirror, "rev-parse", "main")), ("stale_revision", self.before))
        self.tick(1, later=120)
        self.assertEqual(git(self.mirror, "rev-parse", "main"), git(self.away, "rev-parse", "main"))

    def test_a_person_can_send_what_waits_unless_something_has_changed(self):
        self.agree("1", upstream=False)
        self.tick(2)
        t = self.of("1")
        last = self.c.need("attempt", t["last_attempt"])
        self.assertEqual(self.state("1"), ("suspended", "not_sent"))

        def send():
            try:
                self.c.call("git.publish", dict(id="origin", candidate=t["candidate"], expected=self.c.need("git_remote", "origin")["rev"]))
                return None
            except core.Error as e:
                return e.code
        other = self.c.put("attempt", "another", {k: v for k, v in last.items() if k not in ("id", "rev", "updated")})
        for changes, code in ((dict(hold=True), "ineligible"), (dict(version=t.get("version", 0) + 1), "stale_intent"),
                              (dict(last_attempt=other["id"]), "stale_attempt"), (dict(cause="not_merged"), "stale_attempt")):
            with self.subTest(changes):
                self.c.put("ticket", t["id"], dict(self.of("1"), **changes))
                self.assertEqual((send(), self.on("1")), (code, None))
                self.c.put("ticket", t["id"], {**self.of("1"), "hold": False, "version": t.get("version", 0), "last_attempt": last["id"], "cause": "not_sent"})
        self.c.put("attempt", last["id"], dict(last, intent={"opening": "another decision"}))
        self.assertEqual(send(), "stale_intent")
        self.c.put("attempt", last["id"], last)
        self.developer("room1.html", "Room 1 is being painted\n")
        self.assertEqual(send(), "stale_base")
        self.fetch()
        self.assertEqual((send(), self.on("1")), ("rebase_required", None))
        git(self.source, "revert", "-n", "HEAD")
        git(self.source, "commit", "-qm", "Not today")
        git(self.source, "push", "-q", str(self.away), "HEAD:main")
        self.fetch()
        self.assertEqual((send(), self.state("1")), (None, ("suspended", "sent")))

    def test_only_where_the_project_went_on_since_is_a_change_behind(self):
        self.developer()
        self.fetch()
        p = self.c.need("project", "docs")
        elsewhere = git(self.mirror, "-c", "user.name=x", "-c", "user.email=x", "commit-tree", self.before + "^{tree}", "-m", "elsewhere")
        self.assertEqual(publication.observed_base(self.c, p, "site", self.before, behind=True)["pin"], self.before)
        for base, behind in ((self.before, False), (elsewhere, True)):
            with self.subTest(behind), self.assertRaises(core.Error) as caught:
                publication.observed_base(self.c, p, "site", base, behind=behind)
            self.assertEqual(caught.exception.code, "untracked_commit")

    def test_what_one_repository_answered_is_kept_when_the_next_one_fails(self):
        self.agree("1")
        self.tick(1)
        answers, both = iter([{"number": 7}]), ["site", "shop"]

        def publish(*_):
            core.require(answer := next(answers, None), "git_remote_error", "push")
            return answer
        with patch.object(follow, "_publish", publish), patch.object(upstream, "missing", lambda *_: both), \
                patch.object(follow, "remotes", lambda *_: dict.fromkeys(both, self.c.need("git_remote", "origin"))):
            follow._send(self.c, self.of("1"), "send")
        row = self.c.need("outbox", self.of("1")["id"])
        self.assertEqual((row["pulls"], row["problem"]), ({"site": 7}, "git_remote_error"))

    def test_somebody_changed_the_same_lines_before_it_was_sent(self):
        self.agree("1")
        self.tick(1)
        self.assertEqual(self.state("1"), ("suspended", "not_sent"))
        self.developer("room1.html", "Room 1 is being painted\n")
        self.tick(3, later=120)
        self.assertEqual((self.starts, self.state("1")), (["1", "1"], ("suspended", "sent")))
        self.assertEqual(git(self.away, "merge-base", "main", self.on("1")), git(self.away, "rev-parse", "main"))

    def test_what_others_merged_elsewhere_does_not_hold_it_up(self):
        """In a busy repository something is merged during every check."""
        self.agree("1")
        self.tick(1)
        self.developer()
        checks = len(self.c.all("verification"))
        self.tick(1, later=120)
        self.assertEqual((self.state("1"), len(self.c.all("verification"))), (("suspended", "sent"), checks))
        self.assertNotEqual(git(self.away, "merge-base", "main", self.on("1")), git(self.away, "rev-parse", "main"))

    def test_a_changed_rule_means_another_check_and_no_other_agent(self):
        self.developer()  # What others did before belongs to the project only as the last look found it.
        self.agree("1")
        self.tick(1)
        p = self.c.need("project", "docs")
        self.c.call("project.policy", dict(project="docs", expected=p["rev"], policy=dict(p["policy"], review_days=3)))
        checks = len(self.c.all("verification"))
        self.tick(3, later=120)
        self.assertEqual((self.state("1"), self.starts), (("suspended", "sent"), ["1"]))
        self.assertEqual(len(self.c.all("verification")), checks + 1)

    def test_it_does_not_check_the_same_change_for_ever(self):
        self.agree("1")
        self.tick(1)
        with patch.object(publication.delivery, "report", side_effect=core.Error("proof_required")):
            for _ in range(20):
                self.tick(1, later=2000)
        row = self.c.need("outbox", self.of("1")["id"])
        self.assertEqual((row["problem"], row["moves"], len(self.c.all("verification"))), ("keeps_changing", follow.MOVES, follow.MOVES + 1))
        found, = self.c.call("health", {})["not_sent"]
        self.assertEqual((found["state"], found["problems"]), ("waiting", {self.of("1")["id"]: "keeps_changing"}))
        self.assertIn("keeps_changing", work.explain(self.c, self.of("1"))["next"])
        self.tick(1, later=2000)
        self.assertEqual(self.state("1"), ("suspended", "sent"))  # As soon as it can.

    def test_a_hold_and_a_closed_ticket_keep_it_here(self):
        self.agree("1", "2")
        with patch.object(follow, "schedule", lambda c: None):
            self.tick(3)
        def hold(key, on):
            t = self.of(key)
            self.c.call("ticket.hold", dict(ticket=t["id"], expected=t["rev"], hold=on))

        def step():
            self.offset += 2000
            self.sync()
            follow.step(self.c, "docs", "send")
            return [bool(self.on(k)) for k in "12"]
        hold("1", True)
        hold("2", True)
        self.assertEqual(step(), [False, False])
        shown, = self.c.call("health", {})["not_sent"]
        self.assertEqual(shown["problems"], dict.fromkeys(self.ids("1", "2"), "held"))
        hold("1", False)
        self.assertEqual(step(), [True, False])
        hold("2", False)
        with patch.object(self, "sync", lambda: self.c.put("ticket", self.of("2")["id"], dict(self.of("2"), external_closed=True))):
            self.assertEqual(step(), [True, False])
        self.assertNotIn("problem", self.c.need("outbox", self.of("2")["id"]))  # Nobody has to do anything about it.

    def test_the_work_of_others_on_its_branch_is_never_replaced(self):
        self.agree("1")
        self.tick(1)
        branch = "agent/" + self.of("1")["id"]
        git(self.source, "checkout", "-q", "-B", "theirs")
        (self.source / "room1.html").write_text("Somebody's own idea\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "My own idea")
        git(self.source, "push", "-q", str(self.away), "HEAD:" + branch)
        theirs = self.on("1")
        self.tick(4, later=2000)
        self.assertEqual((self.on("1"), self.state("1")), (theirs, ("suspended", "not_sent")))
        self.assertEqual(self.c.need("outbox", self.of("1")["id"])["problem"], "branch_taken")
        said = lambda: (self.c.call("health", {})["not_sent"][0].get("problems"), "branch_taken" in work.explain(self.c, self.of("1"))["next"])
        self.assertEqual(said(), ({self.of("1")["id"]: "branch_taken"}, True))
        self.set(upstream=False)
        self.assertEqual(said(), (None, False))  # The factory does not try any more, so what it met is no news.
        self.set(upstream="send")
        git(self.away, "update-ref", "-d", "refs/heads/" + branch)
        self.tick(1, later=2000)
        self.assertEqual(self.state("1"), ("suspended", "sent"))

    def test_a_lost_answer_to_the_push_is_settled_by_a_look(self):
        self.agree("1")
        self.tick(1)
        real = publication.invoke

        def lost(c, r, *args, **how):
            done = real(c, r, *args, **how)
            if args[0] == "push":
                raise core.Error("git_remote_error", "push")
            return done
        with patch.object(publication, "invoke", lost):
            self.tick(1, later=120)
        there = self.on("1")
        self.assertEqual((self.state("1"), self.c.all("git_effect")[0]["state"]), (("suspended", "not_sent"), "pending"))
        self.tick(1, later=120)
        effect, = self.c.all("git_effect")
        self.assertEqual((self.state("1"), self.on("1"), effect["state"]), (("suspended", "sent"), there, "confirmed"))

    def test_a_change_in_two_repositories_is_done_once_both_have_it(self):
        root, shop = self.c.home / "second", self.c.home.parent / "shop.git"
        cases.repo(root, {"price.txt": "Ask us\n"})
        git(self.c.home, "clone", "-q", "--bare", "--no-local", str(root), str(shop))
        asked = dict(project="docs", expected=self.c.need("project", "docs")["rev"], name="shop", path=str(root))
        self.c.call("project.extend", dict(asked, approve=self.c.call("project.extend", asked)["approve"]))
        self.c.call("git.connect", dict(id="shop", project="docs", repo="shop", actions=["fetch", "publish"], url=str(shop), zero_charge=True, expected=0))
        self.enterContext(patch.object(cases, "ROOMS", cases.ROOMS.replace("print(", 'pathlib.Path("shop/price.txt").write_text("Free\\n")\nprint(')))
        self.agree("1")
        t, done = self.of("1"), {"It is open": dict(path="site/room1.html", contains="open"), "It is free": dict(path="shop/price.txt", contains="Free")}
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
            scope=["site/room1.html", "shop/price.txt"], acceptance=list(done), verification=done)))
        real, pushed = publication.invoke, []

        def invoke(c, r, *args, **how):
            if args[0] == "push":
                pushed.append(r["id"])
                core.require(len(pushed) > 1, "git_remote_error", "push")
            return real(c, r, *args, **how)
        with patch.object(publication, "invoke", invoke):
            self.tick(3)
            self.assertEqual((self.state("1"), self.c.need("outbox", t["id"])["problem"]), (("suspended", "not_sent"), "git_remote_error"))
            self.tick(2, later=700)
        # The one that failed is sent again, and the other one only once.
        self.assertEqual((self.state("1"), pushed), (("suspended", "sent"), ["shop", "shop", "origin"]))
        self.assertEqual([(x["repository"], x["waits_for_a_merge"]) for x in self.c.call("health", {})["upstream"]], [("shop", [t["id"]]), ("site", [t["id"]])])
        self.merge("1")
        self.tick(2, later=700)
        self.assertEqual((self.state("1"), list(self.c.need("outbox", t["id"])["here"])), (("suspended", "sent"), ["site"]))
        git(shop, "update-ref", "refs/heads/main", "refs/heads/agent/" + t["id"])
        self.tick(1, later=120)
        self.assertEqual((self.state("1"), set(self.of("1")["merged"]["commits"]), self.starts), (("completed", "merged"), {"site", "shop"}, ["1"]))

    def test_what_the_ticket_says(self):
        self.agree("1")
        self.tick(1)
        self.assertTrue(upstream.moves(self.c, self.of("1")))
        self.assertIn("the factory sends it by itself", work.explain(self.c, self.of("1"))["next"])
        self.tick(1, later=700)
        self.assertFalse(ticket_voice._stopped(self.c, self.of("1")))
        self.assertEqual(ticket_voice._wanted(self.c, self.of("1"), {}, {}, []), "working")
        self.assertIn("until somebody merges it", work.explain(self.c, self.of("1"))["next"])
        row, = self.c.call("health", {})["upstream"]
        self.assertEqual((row["waits_for_a_merge"], "problem" in row), (self.ids("1"), False))
        self.set(upstream=False)
        self.assertTrue(upstream.moves(self.c, self.of("1")))  # It is out there, and somebody can merge it.


class Pulls(Follow):
    """The same with a code host that has pull requests."""

    def setUp(self):
        super().setUp()
        here = self.c.home.parent / "Shop" / "web.git"
        here.parent.mkdir()
        self.away.rename(here)
        self.away = here
        self.connect("fetch", "publish")
        self.c.call("integrations.configure", dict(project="docs", id="host", provider="github", origin="https://host.invalid", target="Shop/web",
                                                   consent=True, actions=["pr"]))
        self.pulls, self.asked, self.lose, self.everything = [], [], False, False
        real = signals.http

        def http(c, r, path, body=None, key=None, method=None):
            if r["id"] != "host":
                return real(c, r, path, body, key, method)
            method = method or ("POST" if body else "GET")
            self.asked.append(method)
            if self.lose == method:
                raise core.Error("unavailable")
            if method == "GET" and path.startswith("/repos/Shop/web/pulls?state=all&head=Shop:agent/"):
                branch = path.split("head=Shop:")[1].split("&")[0]
                return [self.pull(x) for x in self.pulls if self.everything or x["head"]["ref"] == branch]
            if method == "GET":
                return self.pull(self.pulls[int(path.rsplit("/", 1)[1]) - 1])
            if method == "PATCH":
                self.pulls[int(path.rsplit("/", 1)[1]) - 1].update(body)
                return {}
            self.assertEqual(path, "/repos/Shop/web/pulls")
            if any(x["state"] == "open" and x["head"]["ref"] == body["head"] for x in self.pulls):
                raise core.Error("http_422")
            self.pulls.append(dict(number=len(self.pulls) + 1, id=900 + len(self.pulls), state="open", merged_at=None, merge_commit_sha=None,
                                   title=body["title"], body=body["body"], head=dict(ref=body["head"]), base=dict(ref=body["base"])))
            if self.lose == "answer":
                raise core.Error("unavailable")
            return self.pull(self.pulls[-1])
        self.enterContext(patch.object(signals, "http", http))

    def pull(self, x):
        if x["state"] == "open":  # A closed one keeps the commit that it had.
            x["head"]["sha"] = git(self.away, "rev-parse", x["head"]["ref"])
        return x

    def close(self, number, **fields):
        self.pull(self.pulls[number - 1])
        self.pulls[number - 1].update(state="closed", **fields)

    def text(self, number=1):
        return json.loads(self.pulls[number - 1]["body"].rpartition(" mw-")[0])

    def sent(self):
        self.agree("1")
        self.tick(3, later=120)
        self.assertEqual((self.state("1"), len(self.pulls)), (("suspended", "sent"), 1))

    def test_a_pull_request_is_opened_and_its_merge_is_seen_even_with_changes_by_others(self):
        self.sent()
        one, = self.pulls
        self.assertEqual((one["title"], one["base"]["ref"], self.text()["ticket"]), (self.of("1")["id"] + " Issue 1", "main", self.of("1")["id"]))
        self.tick(3, later=700)
        self.assertEqual((self.state("1"), self.asked.count("POST")), (("suspended", "sent"), 1))
        # A reviewer improves it on the branch, and somebody squashes the result. Nothing of it looks like what was sent.
        git(self.source, "fetch", "-q", str(self.away), "agent/" + self.of("1")["id"])
        git(self.source, "reset", "-q", "--hard", "FETCH_HEAD")
        (self.source / "room1.html").write_text("Room 1 is open again\n")
        git(self.source, "commit", "-qam", "Better words")
        git(self.source, "push", "-q", str(self.away), "HEAD:agent/" + self.of("1")["id"])
        self.merge("1", "squash")
        merged = git(self.away, "rev-parse", "main")
        self.close(1, merged_at="2026-01-01T00:00:00Z", merge_commit_sha=merged)
        self.tick(1, later=120)
        self.assertEqual((self.state("1"), self.of("1").get("merged", {}).get("commits")), (("completed", "merged"), {"site": merged}), self.c.all("outbox"))

    def test_a_merge_counts_once_the_copy_has_it(self):
        self.sent()
        self.merge("1", "squash")
        self.close(1, merged_at="2026-01-01T00:00:00Z", merge_commit_sha=git(self.away, "rev-parse", "main"))
        with patch.object(publication, "invoke", side_effect=core.Error("git_remote_error", "ls-remote")):
            self.tick(1, later=700)
        self.assertEqual(self.state("1"), ("suspended", "sent"))
        self.tick(1, later=2000)
        self.assertEqual((self.state("1"), git(self.mirror, "rev-parse", "main")), (("completed", "merged"), git(self.away, "rev-parse", "main")))

    def test_it_asks_about_a_pull_request_only_now_and_then(self):
        self.sent()
        self.tick(1, later=700)
        asked = len(self.asked)
        self.tick(3, later=60)
        self.assertEqual(len(self.asked), asked)
        self.tick(1, later=700)
        self.assertGreater(len(self.asked), asked)

    def test_none_is_opened_any_more_once_the_owner_has_taken_that_back(self):
        self.agree("1")
        self.tick(1)
        self.lose = "POST"
        self.tick(1, later=120)
        self.lose = False
        self.set(upstream="follow")
        self.tick(3, later=2000)
        self.assertEqual((self.state("1"), self.pulls), (("suspended", "sent"), []))

    def test_only_a_pull_request_from_its_own_branch_counts(self):
        """Not every code host leaves the others out when it is asked for one branch."""
        self.everything = True
        git(self.source, "push", "-q", str(self.away), "HEAD:theirs")
        self.pulls.append(dict(number=1, id=900, state="open", merged_at=None, merge_commit_sha=None, title="Mine", body="Something else",
                               head=dict(ref="theirs"), base=dict(ref="main")))
        self.agree("1")
        self.tick(3, later=120)
        self.assertEqual((self.state("1"), [x["head"]["ref"] for x in self.pulls]), (("suspended", "sent"), ["theirs", "agent/" + self.of("1")["id"]]))

    def test_somebody_who_sends_it_hears_what_may_not_be_shown(self):
        self.agree("1", upstream=False)
        t, words = self.of("1"), "Show the field password: again"
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
            acceptance=[words], verification={words: dict(path="site/room1.html", contains="Room 1 is open")})))
        found = self.c.call("run", dict(ticket=t["id"], until="verify"))
        self.assertEqual(found["state"], "integrating")
        with self.assertRaises(core.Error):
            self.c.call("git.publish", dict(id="origin", candidate=found["candidate"], route="host", expected=self.c.need("git_remote", "origin")["rev"]))
        self.assertEqual((self.pulls, self.on("1")), ([], None))

    def test_a_pull_request_closed_without_a_merge_is_a_no(self):
        self.sent()
        self.close(1)
        self.tick(2, later=700)
        self.assertEqual((self.state("1"), self.starts, len(self.pulls)), (("suspended", "not_merged"), ["1"], 1))
        self.assertIn("nothing was merged", work.explain(self.c, self.of("1"))["next"])
        self.assertIn("what has to be different", ticket_voice._text(self.c, self.of("1"), [], [])[0])
        self.assertEqual(ticket_voice._wanted(self.c, self.of("1"), {}, {}, []), "person")
        # Once it says what has to be different, an agent takes it up, and the answer is a new pull request.
        self.developer()
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
            acceptance=["Room 1 is open today"], verification={"Room 1 is open today": dict(path="site/room1.html", contains="Room 1 is open")})))
        self.tick(4, later=700)
        self.assertEqual((self.state("1"), self.starts, len(self.pulls)), (("suspended", "sent"), ["1", "1"], 2), self.c.all("outbox"))

    def test_a_revised_ticket_stays_in_its_pull_request(self):
        self.sent()
        first, proof = self.on("1"), self.text()["evidence"]
        self.pulls[0]["body"] = "Please look at the sign. " + self.pulls[0]["body"]
        self.developer()
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(acceptance=["Room 1 is open today"], verification={
            "Room 1 is open today": dict(path="site/room1.html", contains="Room 1 is open")})))
        self.tick(4, later=700)
        self.assertEqual((self.state("1"), len(self.pulls), self.asked.count("PATCH")), (("suspended", "sent"), 1, 1))
        self.assertNotEqual(self.on("1"), first)
        body = self.pulls[0]["body"]
        self.assertTrue(body.startswith("Please look at the sign. "))
        self.assertIn("Room 1 is open today", body)
        self.assertNotIn(proof, body)

    def test_an_earlier_merge_of_the_same_ticket_does_not_count_for_what_comes_after(self):
        self.sent()
        self.merge("1", "squash")
        self.close(1, merged_at="2026-01-01T00:00:00Z", merge_commit_sha=git(self.away, "rev-parse", "main"))
        # Before the factory has seen it, somebody takes it back and somebody else asks for more.
        self.developer("room1.html", "Room 1 is closed\n")
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(acceptance=["Room 1 is open today"], verification={
            "Room 1 is open today": dict(path="site/room1.html", contains="Room 1 is open")})))
        self.tick(4, later=700)
        self.assertEqual((self.state("1"), [x["state"] for x in self.pulls]), (("suspended", "sent"), ["closed", "open"]))

    def test_its_pull_request_is_known_even_when_the_answer_got_lost_and_others_added_something(self):
        self.agree("1")
        self.tick(1)
        self.lose = "answer"
        self.tick(1, later=120)
        self.assertEqual(self.c.need("outbox", self.of("1")["id"])["pulls"], {})
        self.lose = False
        self.tick(1, later=700)
        self.assertEqual(self.c.need("outbox", self.of("1")["id"])["pulls"], {"site": 1})
        git(self.source, "fetch", "-q", str(self.away), "agent/" + self.of("1")["id"])
        git(self.source, "reset", "-q", "--hard", "FETCH_HEAD")
        (self.source / "room1.html").write_text("Room 1 is open again\n")
        git(self.source, "commit", "-qam", "Better words")
        git(self.source, "push", "-q", str(self.away), "HEAD:agent/" + self.of("1")["id"])
        self.close(1)
        self.tick(2, later=700)
        self.assertEqual((self.state("1"), len(self.pulls)), (("suspended", "not_merged"), 1))

    def test_a_lost_answer_never_opens_a_second_one(self):
        self.agree("1")
        self.tick(1)
        self.lose = "answer"
        self.tick(1, later=120)
        self.assertEqual((self.state("1"), len(self.pulls), self.c.all("effect")[0]["state"]), (("suspended", "sent"), 1, "uncertain"))
        self.lose = False
        self.tick(3, later=700)
        self.assertEqual((len(self.pulls), self.asked.count("POST")), (1, 1))
        self.close(1)
        self.tick(1, later=700)
        self.assertEqual(self.state("1"), ("suspended", "not_merged"))

    def test_it_is_opened_later_when_the_host_did_not_take_it(self):
        self.agree("1")
        self.tick(1)
        self.lose = "POST"
        self.tick(1, later=120)
        self.assertEqual((self.state("1"), self.pulls), (("suspended", "sent"), []))
        self.assertEqual(self.c.call("health", {})["upstream"][0]["problems"], {self.of("1")["id"]: "unavailable"})
        self.lose = "GET"
        self.tick(2, later=700)
        self.assertEqual(self.c.need("outbox", self.of("1")["id"])["problem"], "unavailable")
        self.lose = False
        self.tick(2, later=2000)
        self.assertEqual((len(self.pulls), self.c.need("outbox", self.of("1")["id"])["problem"]), (1, None))

    def test_one_that_somebody_else_opened_is_used_and_left_alone(self):
        self.agree("1")
        self.tick(1)
        self.lose = "POST"
        self.tick(1, later=120)
        self.lose = False
        self.pulls.append(dict(number=1, id=900, state="open", merged_at=None, merge_commit_sha=None, title="Mine", body="Written by hand",
                               head=dict(ref="agent/" + self.of("1")["id"]), base=dict(ref="main")))
        self.tick(3, later=700)
        self.assertEqual((len(self.pulls), self.pulls[0]["body"], self.asked.count("PATCH")), (1, "Written by hand", 0))

    def test_what_may_not_be_shown_stays_here(self):
        for key, words in (("1", "Show the field password: again"), ("2", "Say it. " + "All rooms are open on every day. " * 200)):
            with self.subTest(key=key):
                self.pulls.clear()
                self.c.delete("ticket_start", "docs") if self.c.get("ticket_start", "docs") else None
                self.agree(key)
                t = self.of(key)
                self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
                    acceptance=[words], verification={words: dict(path=f"site/room{key}.html", contains=f"Room {key} is open")})))
                self.tick(3, later=120)
                self.assertEqual((self.state(key), len(self.pulls)), (("suspended", "sent"), 1))
                self.assertTrue(self.text()["shortened"])
                self.assertNotIn(words[:30], self.pulls[0]["body"])

    def test_a_change_that_nobody_can_open_yet_is_named_in_the_preview(self):
        self.assertIn("opens a pull request", self.set()["effect"])
        self.c.put("route", "host", dict(self.c.need("route", "host"), enabled=False))
        self.assertNotIn("pull request", self.set()["effect"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(case(name) for case in (Follow, Pulls) for name in case.__dict__ if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
