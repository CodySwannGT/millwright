"""A finished change belongs in the repository where its project lives. Until it has been sent there, it waits."""
import subprocess
import unittest
from unittest.mock import patch

from test_control import git, patch as diff
import test_ticket_agent as shared
from test_ticket_agent import agents, core, work
import delivery
import economy_routes
import publication
import ticket_voice
import upstream


class NotSent(shared.Case):
    limited, tick = shared.Agents.limited, shared.Agents.tick

    def setUp(self):
        super().setUp()
        self.source, self.away = self.c.home / "source", self.c.home.parent / "away.git"
        git(self.c.home, "clone", "-q", "--bare", "--no-local", str(self.source), str(self.away))
        self.mirror = self.c.need("project", "docs")["mirrors"]["site"]
        self.before = git(self.mirror, "rev-parse", "main")

    def set(self, *args, **fields):
        """Here nobody has agreed that the factory sends anything by itself. See test_follow for that."""
        return super().set(*args, **{"upstream": False, **fields})

    def connect(self, *actions, **fields):
        old = self.c.get("git_remote", "origin", {}).get("rev", 0)
        return self.c.call("git.connect", dict(id="origin", project="docs", repo="site", actions=list(actions), url=str(self.away),
                                               zero_charge=True, expected=old, **fields))

    def end(self, name="origin"):
        return self.c.call("git.disconnect", dict(id=name, expected=self.c.need("git_remote", name)["rev"]))

    def shop(self):
        """The project gets a second repository, and that one is connected as well."""
        root = self.c.home / "second"
        shared.repo(root, {"price.txt": "Ask us\n"})
        asked = dict(project="docs", expected=self.c.need("project", "docs")["rev"], name="shop", path=str(root))
        self.c.call("project.extend", dict(asked, approve=self.c.call("project.extend", asked)["approve"]))
        self.c.call("git.connect", dict(id="shop", project="docs", repo="shop", actions=["fetch", "publish"], url=str(self.away), zero_charge=True, expected=0))

    def fetch(self):
        return self.c.call("git.fetch", dict(id="origin", expected=self.c.need("git_remote", "origin")["rev"]))

    def work_on(self, *keys):
        self.limited(*keys)
        self.spent = False
        self.tick(len(keys) + 1)

    def developer(self, name="lesson.md", text="Never open on Sunday\n"):
        """Somebody else merges a change where the project lives."""
        git(self.source, "fetch", "-q", str(self.away), "main")
        git(self.source, "reset", "-q", "--hard", "FETCH_HEAD")
        (self.source / name).write_text(text)
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "a developer's change")
        git(self.source, "push", "-q", str(self.away), "HEAD:main")

    def send(self, key):
        found = self.c.call("run", dict(ticket=self.of(key)["id"], until="verify"))
        self.assertEqual(found["state"], "integrating")
        return self.c.call("git.publish", dict(id="origin", candidate=found["candidate"], expected=self.c.need("git_remote", "origin")["rev"]))

    def health(self):
        found = self.c.call("health", {})
        self.assertNotIn("not_sent", str(found["alerts"]))  # An alert would hold up updates of the whole factory.
        return [(x["project"], x["repository"], x["state"], x["tickets"]) for x in found.get("not_sent", [])]

    def ids(self, *keys):
        return sorted(self.of(key)["id"] for key in keys)

    def waits(self, key):
        t = self.of(key)
        return (t["state"], t["cause"], t["attempt"], work.counted(t)) == ("suspended", "not_sent", None, 0)

    def test_a_finished_change_waits_and_is_sent_without_another_agent(self):
        self.connect("fetch", "publish")
        self.work_on("1", "2")
        self.assertTrue(self.waits("1") and self.waits("2"))
        self.tick(2, later=4000)
        self.assertEqual(self.starts, ["1", "2"])  # Nobody starts over.
        self.assertEqual(git(self.mirror, "rev-parse", "main"), self.before)
        self.assertEqual(self.c.all("release"), [])
        self.assertEqual(self.health(), [("docs", "site", "waiting", self.ids("1", "2"))])
        said = work.explain(self.c, self.of("1"))
        self.assertIn("git.publish", said["next"])
        self.assertIn("suspended", said["reasons"])
        # It is open, and no failure of the agent that made it.
        self.assertEqual([(x["pending"], x["accepted"]) for x in economy_routes.history(self.c, "docs")], [(True, False)] * 2)
        self.assertIn("finished and checked", ticket_voice._text(self.c, self.of("1"), [], [])[0])

        # Both sides still fit together, and what was finished goes on top of what somebody else did.
        self.developer()
        self.fetch()
        sent = self.send("1")
        self.assertEqual(self.starts, ["1", "2"])
        self.assertEqual(git(self.away, "show", sent["ref"] + ":room1.html"), "Room 1 is open")
        self.assertEqual(git(self.away, "show", sent["ref"] + ":lesson.md"), "Never open on Sunday")
        self.assertEqual(self.health(), [("docs", "site", "waiting", self.ids("2"))])

    def test_whoever_sent_it_may_go_on_with_it_as_before(self):
        self.connect("fetch", "publish")
        self.work_on("1")
        self.send("1")
        fence = self.c.need("attempt", self.of("1")["attempt"])["fence"]
        landed = self.c.call("run", {"ticket": self.of("1")["id"], "continue": fence, "until": "land"})
        self.assertEqual(landed["state"], "staging")
        done = self.c.call("run", {"ticket": self.of("1")["id"], "continue": fence})
        self.assertEqual((done["state"], self.starts), ("completed", ["1"]))
        # Now both sides have it, and that goes well only until somebody squashes it there.
        self.assertEqual(self.health(), [("docs", "site", "sent_and_here", self.ids("1"))])
        self.assertIn("with a merge commit", self.c.call("health", {})["not_sent"][0]["next"])
        ref = "refs/heads/agent/" + self.of("1")["id"]
        git(self.source, "fetch", "-q", str(self.away), ref)
        git(self.source, "merge", "-q", "--squash", "FETCH_HEAD")
        git(self.source, "commit", "-qm", "squashed")
        git(self.source, "push", "-q", str(self.away), "HEAD:main")
        with self.assertRaises(core.Error):
            self.fetch()
        self.assertEqual(self.health(), [("docs", "site", "sent_and_here", self.ids("1"))])
        git(self.source, "fetch", "-q", str(self.away), ref)
        git(self.source, "merge", "-q", "--no-ff", "-m", "both together", "FETCH_HEAD")
        git(self.source, "push", "-q", str(self.away), "HEAD:main")
        self.fetch()
        self.assertEqual(self.health(), [])

    def test_without_saying_so_it_waits_for_the_merge_there(self):
        """Otherwise the copy would have a commit that the repository gets under another name, and every later fetch fails."""
        self.connect("fetch", "publish")
        self.work_on("1")
        self.send("1")
        found = self.c.call("run", {"ticket": self.of("1")["id"], "continue": self.c.need("attempt", self.of("1")["attempt"])["fence"]})
        self.assertEqual((found["state"], found["cause"], self.starts, self.health()), ("suspended", "sent", ["1"], []))
        self.assertEqual(git(self.mirror, "rev-parse", "main"), self.before)

    def test_only_a_project_that_lives_elsewhere_waits(self):
        for actions, waits in ((("fetch",), True), (("publish",), True), ((), True), (None, False)):
            with self.subTest(actions=actions):
                self.end() if actions is None else self.connect(*actions)
                self.assertEqual((upstream.connected(self.c, "docs"), upstream.connected(self.c, "shop")), ({"site"} if waits else set(), set()))
                plan = self.c.call("start.set", dict(project="docs", tickets="everything", expected=0))
                self.assertEqual("waits until somebody sends it" in plan["effect"], waits)
                self.assertNotIn("somebody sends it", self.c.call("start.set", dict(project="docs", tickets="ask", expected=0))["effect"])
        # Restoring a backup switches every connection off. That neither ends one nor brings back one that has ended.
        self.c.put("git_remote", "origin", dict(self.c.need("git_remote", "origin"), enabled=False, actions=[]))
        self.assertEqual(upstream.connected(self.c, "docs"), set())
        self.connect("fetch")
        self.c.put("git_remote", "origin", dict(self.c.need("git_remote", "origin"), enabled=False, actions=[]))
        self.assertEqual(upstream.connected(self.c, "docs"), {"site"})
        ended = self.end()
        self.assertFalse(ended["actions"] or "enabled" in ended)  # That is how the version before this one knows it.
        self.work_on("1")
        self.assertEqual((self.of("1")["state"], self.health()), ("completed", []))
        self.assertNotEqual(git(self.mirror, "rev-parse", "main"), self.before)

    def test_somebody_who_wants_it_only_here_can_still_say_so(self):
        self.connect("fetch", "publish")
        self.work_on("1")
        landed = self.c.call("run", dict(ticket=self.of("1")["id"], until="land"))
        self.assertEqual((landed["state"], self.starts), ("staging", ["1"]))
        done = self.c.call("run", {"ticket": landed["id"], "continue": self.c.need("attempt", landed["attempt"])["fence"]})
        self.assertEqual(done["state"], "completed")  # It had begun to land, so it is finished.
        self.assertEqual(self.health(), [("docs", "site", "only_here", self.ids("1"))])

    def test_what_nobody_sent_in_time_still_needs_no_agent(self):
        self.connect("fetch", "publish")
        self.work_on("1")
        for _ in range(2):
            self.c.call("run", dict(ticket=self.of("1")["id"], until="verify"))
            self.offset += 4000
            self.tick()
            self.assertTrue(self.waits("1"), self.of("1"))
        self.send("1")
        self.assertEqual(self.starts, ["1"])

    def hold(self, key, on):
        t = self.of(key)
        self.c.call("ticket.hold", dict(ticket=t["id"], expected=t["rev"], hold=on))

    def test_a_hold_while_somebody_sends_it_costs_no_second_agent(self):
        self.connect("fetch", "publish")
        self.work_on("1")
        self.c.call("run", dict(ticket=self.of("1")["id"], until="verify"))
        self.hold("1", True)
        self.tick(2)
        self.assertTrue(self.waits("1"), self.of("1"))
        self.assertEqual(self.health(), [("docs", "site", "waiting", self.ids("1"))])
        self.hold("1", False)
        self.tick(4, later=60)
        self.assertTrue(self.waits("1"), self.of("1"))
        sent = self.send("1")
        self.hold("1", True)  # It is there already, and nobody has gone on with it.
        self.tick(2)
        self.hold("1", False)
        self.tick(4, later=60)
        self.assertEqual((self.starts, self.of("1")["state"], self.of("1")["cause"], git(self.mirror, "rev-parse", "main")),
                         (["1"], "suspended", "sent", self.before), sent)
        # Nobody has agreed here that the factory looks by itself. Whoever fetches what was merged gets the answer.
        git(self.away, "update-ref", "refs/heads/main", sent["sha"])
        self.fetch()
        self.assertEqual((self.of("1")["state"], self.of("1")["cause"]), ("completed", "merged"))

    def test_work_that_was_finished_before_a_hold_is_not_paid_for_again(self):
        """Where the project lives in the factory alone, a hold can come between the check and the landing."""
        self.limited("1")
        self.spent = False
        found = self.c.call("run", dict(ticket=self.of("1")["id"], until="verify"))
        self.assertEqual(found["state"], "integrating")
        self.hold("1", True)
        self.tick(2)
        self.assertEqual((self.of("1")["state"], self.of("1")["cause"]), ("suspended", "ineligible"))
        self.hold("1", False)
        self.tick(3, later=60)
        self.assertEqual((self.of("1")["state"], self.starts), ("completed", ["1"]))

    def test_a_hold_before_the_check_has_passed_lifts_no_limit(self):
        """What has not been checked yet is not finished. It goes on only within the attempts that the ticket has."""
        for key, until in (("1", "commit"), ("2", "verify")):
            with self.subTest(until=until):
                self.limited(key)
                self.spent = False
                t = self.of(key)
                self.c.put("ticket", t["id"], dict(t, max_attempts=1))
                self.c.call("run", dict(ticket=t["id"], until=until))
                self.hold(key, True)
                self.tick(2)
                t = self.of(key)
                self.assertEqual((t["state"], t["cause"], bool(t["checkpoint"])), ("suspended", "ineligible", True))
                self.assertEqual("attempt_limit" in work.explain(self.c, t)["reasons"], until == "commit")
                self.assertEqual(bool(t.get("drafted")), until == "verify")

    def test_a_hold_while_it_lands_does_not_start_it_over(self):
        self.limited("1")
        self.spent = False
        found = self.c.call("run", dict(ticket=self.of("1")["id"], until="verify"))
        self.c.put("pr", found["candidate"], dict(project="docs", state="landing"))
        self.hold("1", True)
        self.tick(2)
        self.assertEqual((self.of("1")["state"], self.of("1").get("drafted")), ("suspended", None))

    def test_a_pause_in_sending_lets_nothing_land_here(self):
        self.connect("fetch", "publish")
        self.work_on("1")
        for actions in (["fetch"], []):
            self.connect(*actions)
            self.tick(4, later=60)
            self.assertTrue(self.waits("1"), self.of("1"))
            for said in (self.c.call("health", {})["not_sent"][0]["next"], work.explain(self.c, self.of("1"))["next"]):
                self.assertIn("git.disconnect", said)
                self.assertNotIn("until verify", said)
        self.assertEqual(git(self.mirror, "rev-parse", "main"), self.before)
        self.connect("fetch", "publish")
        self.assertIn("until verify", work.explain(self.c, self.of("1"))["next"])
        self.send("1")
        self.assertEqual(self.starts, ["1"])

    def test_it_lands_here_when_the_connection_of_its_own_repository_has_ended(self):
        self.connect("fetch", "publish")
        self.shop()
        self.work_on("1")
        self.end("shop")
        self.tick(4, later=60)
        self.assertTrue(self.waits("1"), self.of("1"))
        self.c.call("git.connect", dict(id="shop", project="docs", repo="shop", actions=["fetch", "publish"], url=str(self.away), zero_charge=True,
                                        expected=self.c.need("git_remote", "shop")["rev"]))
        self.end()
        self.assertEqual(upstream.connected(self.c, "docs"), {"shop"})
        self.tick(4, later=60)
        self.assertEqual((self.of("1")["state"], self.starts), ("completed", ["1"]))

    def test_it_lands_here_once_the_owner_has_ended_the_connection(self):
        self.connect("fetch", "publish")
        self.work_on("1", "2")
        self.hold("2", True)
        with self.assertRaises(core.Error):  # Somebody else has changed it in the meantime.
            self.c.call("git.disconnect", dict(id="origin", expected=self.c.need("git_remote", "origin")["rev"] + 1))
        self.assertEqual(self.end()["actions"], [])
        self.tick(4, later=60)
        self.assertEqual((self.of("1")["state"], self.starts), ("completed", ["1", "2"]))
        self.assertEqual(git(self.mirror, "show", "main:room1.html"), "Room 1 is open")
        self.assertTrue(self.waits("2"))
        self.assertIn("lands here by itself", work.explain(self.c, self.of("2"))["next"])
        self.hold("2", False)
        self.tick(4, later=60)
        self.assertEqual((self.of("2")["state"], self.starts), ("completed", ["1", "2"]))

    def test_an_app_that_may_do_less_than_before_does_not_end_the_connection(self):
        self.connect("fetch", "publish")
        self.c.put("git_remote", "origin", dict(self.c.need("git_remote", "origin"), github_app="origin", enabled=True, actions=[]))
        self.work_on("1")
        self.assertTrue(self.waits("1"), self.of("1"))
        self.assertEqual((self.health(), git(self.mirror, "rev-parse", "main")), ([("docs", "site", "waiting", self.ids("1"))], self.before))

    def test_a_push_that_was_cut_off_does_not_count_as_sent(self):
        self.connect("fetch", "publish")
        self.work_on("1")
        found, real = self.c.call("run", dict(ticket=self.of("1")["id"], until="verify")), publication.invoke

        def dies(c, r, *args):
            if args[0] == "push":
                raise KeyboardInterrupt
            return real(c, r, *args)
        with patch.object(publication, "invoke", dies), self.assertRaises(KeyboardInterrupt):
            self.c.call("git.publish", dict(id="origin", candidate=found["candidate"], expected=self.c.need("git_remote", "origin")["rev"]))
        self.c.db.rollback()
        self.c.lock()
        self.assertEqual([(e["state"], e["candidate"]) for e in self.c.all("git_effect")], [("pending", found["candidate"])])
        self.assertEqual(upstream.missing(self.c, self.c.need("candidate", found["candidate"])), ["site"])
        self.offset += 4000
        self.tick()
        self.assertTrue(self.waits("1"), self.of("1"))
        self.send("1")
        self.assertEqual(self.starts, ["1"])

    def test_what_another_ticket_landed_earlier_lets_nothing_through(self):
        self.work_on("1")
        self.assertEqual(self.of("1")["state"], "completed")
        self.connect("fetch", "publish")
        self.complete("2", scope=["site/room2.html"], acceptance=["Open"], verification={"Open": dict(path="site/room2.html", contains="Room 2 is open")})
        self.tick(2)
        self.assertTrue(self.waits("2"), self.of("2"))

    def test_a_rule_that_changed_since_is_kept_to(self):
        self.connect("fetch", "publish")
        self.work_on("1")
        t = self.of("1")
        last = self.c.need("attempt", t["last_attempt"])
        self.c.put("attempt", last["id"], dict(last, intent={"opening": "another decision"}))
        self.send("1")
        self.assertEqual(self.starts, ["1", "1"])

    def test_health_names_only_what_somebody_still_has_to_send_and_where(self):
        self.connect("fetch", "publish")
        self.shop()
        self.work_on("1", "2")
        self.assertEqual(self.health(), [("docs", "site", "waiting", self.ids("1", "2"))])  # Nothing changed in the shop.
        self.c.put("ticket", self.of("2")["id"], dict(self.of("2"), external_closed=True))
        self.assertEqual(self.health(), [("docs", "site", "waiting", self.ids("1"))])

    def test_a_ticket_that_changed_since_needs_an_agent_again(self):
        self.connect("fetch", "publish")
        self.work_on("1")
        t = self.of("1")
        self.c.put("ticket", t["id"], dict(t, version=t.get("version", 0) + 1))
        self.send("1")
        self.assertEqual(self.starts, ["1", "1"])

    def test_ready_made_edits_are_made_once(self):
        self.connect("fetch", "publish")
        self.limited()
        self.spent = False
        line = "Friday 9-18"
        self.complete("1", acceptance=[line], verification={line: dict(path="site/hours.html", contains=line)},
                      edits=[{"site": diff("hours.html", "Friday 9-17\n", line + "\n")}])
        self.tick(2)
        self.assertTrue(self.waits("1"), self.of("1"))
        t = self.of("1")
        self.c.put("ticket", t["id"], dict(t, version=t.get("version", 0) + 1))
        self.assertEqual(git(self.away, "show", self.send("1")["ref"] + ":hours.html"), line)

    def test_what_has_begun_to_land_is_finished(self):
        self.connect("fetch", "publish")
        self.work_on("1")
        cand = self.c.need("candidate", self.of("1")["candidate"])
        self.assertEqual((upstream.missing(self.c, cand), upstream.ends(self.c, cand)), (["site"], "not_sent"))
        self.c.put("pr", cand["id"], dict(project="docs", state="landing"))
        self.assertEqual((upstream.missing(self.c, cand), upstream.ends(self.c, cand)), ([], None))
        self.assertEqual(self.health(), [("docs", "site", "waiting", self.ids("1"))])  # It is not in the copy yet.

    def test_a_refused_start_leaves_it_waiting(self):
        self.connect("fetch", "publish")
        self.work_on("1")
        t = self.of("1")
        self.c.call("ticket.hold", dict(ticket=t["id"], expected=t["rev"], hold=True))
        self.c.commit()
        self.c.lock()
        with self.assertRaises(core.Error) as caught:
            self.c.call("run", dict(ticket=t["id"], until="verify"))
        self.assertEqual(caught.exception.code, "ineligible")
        self.c.db.rollback()  # As the service does after every refusal.
        self.c.lock()
        self.assertTrue(self.waits("1"))

    def test_health_names_what_an_older_version_left_only_here(self):
        self.connect("fetch", "publish")
        with patch.object(upstream, "ends", lambda *_: None):
            self.work_on("1", "2")
        self.assertEqual([self.of(k)["state"] for k in "12"], ["completed"] * 2)
        found = [("docs", "site", "only_here", self.ids("1", "2"))]
        self.assertEqual(self.health(), found)
        self.developer()
        with self.assertRaises(core.Error) as caught:
            self.fetch()
        self.assertEqual(caught.exception.message, "merge-base")
        self.assertIn("how to bring both together", caught.exception.next)
        # A release that changes no file has nothing to send.
        p = self.c.need("project", "docs")
        self.c.call("release.request", dict(id="SHIP", project="docs", expected=p["rev"], pins=delivery.heads(p), authorized=True))
        self.assertEqual(self.c.call("run", dict(ticket="SHIP"))["state"], "completed")
        self.assertEqual(self.health(), found)

        # The way out that the guide describes: a branch of its own there, merged and not squashed. Then a fetch works again.
        git(self.mirror, "push", "-q", str(self.away), "refs/heads/main:refs/heads/factory-changes")
        git(self.source, "fetch", "-q", str(self.away), "factory-changes")
        git(self.source, "merge", "-q", "--no-ff", "-m", "what the factory did", "FETCH_HEAD")
        git(self.source, "push", "-q", str(self.away), "HEAD:main")
        self.fetch()
        self.assertEqual(self.health(), [])
        self.assertEqual(git(self.mirror, "show", "main:lesson.md"), "Never open on Sunday")
        self.assertEqual(git(self.mirror, "show", "main:room2.html"), "Room 2 is open")

    def test_what_landed_before_the_connection_is_not_news(self):
        self.work_on("1")
        self.offset += 10
        self.connect("fetch", "publish")
        self.assertEqual(self.health(), [])
        # Once somebody has looked there, it is known.
        self.c.put("git_observation", core.digest(["docs", "site"]), dict(ref="refs/heads/main", pin=self.before))
        self.assertEqual(self.health(), [("docs", "site", "only_here", self.ids("1"))])

    def test_no_ticket_builds_on_one_that_does_not_land_by_itself(self):
        self.connect("fetch", "publish")
        self.work_on("1")
        t = self.of("1")
        slot = self.c.need("attempt", t["last_attempt"])
        with patch.object(work, "movable", lambda *_: self.fail("It was about to look for another ticket to build on.")):
            self.assertIsNone(work.stack(self.c, t, slot))


def load_tests(*_):
    return unittest.TestSuite(NotSent(name) for name in vars(NotSent) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
