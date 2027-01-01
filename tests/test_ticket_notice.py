"""What an agent notices becomes a ticket of its own. Its work and its ticket stay as they are."""
import json
import sys
import unittest
from unittest.mock import patch

from test_runtime import IMAGE
import test_ticket_start as shared
from test_ticket_start import CLAIM, core, work

sys.path.insert(0, str(shared.ROOT / "engine"))
import agents
import response_edits
import signals
import ticket_notice
import ticket_start

FOUND = dict(title="Phone number is missing", problem="The contact page has no phone number.", where="app/contact.html")
AGENT = """import json, pathlib, sys
given = json.load(sys.stdin)
pathlib.Path("app/index.html").write_text("Hours " + given["request"])
told = pathlib.Path(sys.argv[1])
told.write_text(json.dumps(given.get("notice")))
print(pathlib.Path(sys.argv[2]).read_text())"""


class Notice(shared.Local.__mro__[1]):
    def setUp(self):
        super().setUp()
        self.told, self.answer = self.c.home / "told", self.c.home / "answer"
        self.c.call("profile.put", dict(id="worker", provider="external", projects=["shop"], image=IMAGE, authorized=True,
                                        argv=["true"], expires=core.now() + 10**6))
        # The real start of an agent, without its container.
        self.enterContext(patch.object(agents, "native", lambda *_: (
            [sys.executable, "-ISc", AGENT, str(self.told), str(self.answer)], None)))
        self.enterContext(patch.object(agents.checks, "private_docker", lambda: ""))

    def work(self, noticed=None, answer=None, t=None, **fields):
        """One agent does one ticket and says what else it saw."""
        t = t or self.ticket(profile="worker", **fields)
        reply = dict(dict(outcome="edited"), **({} if noticed is None else dict(noticed=noticed)))
        self.answer.write_text(answer or json.dumps(reply))
        before = {x["id"] for x in self.c.all("ticket")}
        done = self.c.call("run", dict(ticket=t["id"], until="commit"))
        self.assertEqual(done["state"], "verifying")
        # The checks need a browser. They are not what this is about.
        self.c.put("ticket", done["id"], dict(done, state="completed", attempt=None))
        self.c.put("attempt", done["attempt"], dict(self.c.need("attempt", done["attempt"]), state="completed", ended=core.now()))
        self.offset += 5
        return done, [x for x in self.c.all("ticket") if x["id"] not in before]

    def ignored(self):
        return [json.loads(r[0])["body"]["why"] for r in self.c.db.execute("SELECT data FROM events WHERE kind='notice_ignored' ORDER BY seq")]

    def test_it_becomes_a_ticket_that_starts_by_itself(self):
        self.set()
        done, (new,) = self.work([FOUND])
        self.assertIn("does not belong to this ticket", json.loads(self.told.read_text()))
        self.assertEqual((new["title"], new["noticed_in"], new["depth"], new["source"]), (FOUND["title"], done["id"], 1, "ticket.notice"))
        self.assertIn("The contact page has no phone number.\n\nWhere: app/contact.html", new["instructions"])
        self.assertFalse(new["authorized"])
        # It says too little to be worked on, and nothing else is in the way.
        self.assertEqual(self.why(new), [])
        self.assertIn("missing_scope", work.blockers(self.c, new))
        self.assertEqual((done["scope"], done["acceptance"]), (["app/index.html"], [CLAIM]))

    def test_it_is_no_part_of_the_ticket_it_was_noticed_in(self):
        self.set()
        done, (new,) = self.work([FOUND])
        self.assertIsNone(new.get("parent"))
        import economy
        _, scopes, _ = economy._available(self.c, new, dict(ceilings=[economy.GLOBAL] * 2))
        self.assertNotIn("ticket:" + done["id"], scopes)

    def test_a_chain_ends_and_waits_for_the_owner(self):
        self.set(limits=dict(chain=1))
        _, (first,) = self.work([FOUND])
        ready = dict(scope=["app/index.html"], acceptance=[CLAIM], verification={CLAIM: ["browser"]}, profile="worker")
        first = self.c.call("ticket.revise", dict(ticket=first["id"], expected=first["rev"], changes=ready))
        _, (second,) = self.work([dict(FOUND, title="Fax number too")], t=first)
        self.assertEqual((second["depth"], self.why(second)), (2, ["authorization", "start_chain"]))

    def test_known_things_open_nothing(self):
        self.set()
        _, (new,) = self.work([FOUND, dict(FOUND, title="phone number is  MISSING.")])
        self.assertEqual(self.work([FOUND])[1], [])
        new = self.c.need("ticket", new["id"])
        # A person said no. An agent does not ask again.
        self.c.call("ticket.cancel", dict(ticket=new["id"], expected=new["rev"], reason="on purpose"))
        self.assertEqual(self.work([FOUND])[1], [])
        self.assertEqual(self.ignored(), ["known_already"] * 3)
        # It was fixed, and it is back.
        self.c.put("ticket", new["id"], dict(self.c.need("ticket", new["id"]), state="completed"))
        _, (again,) = self.work([FOUND])
        self.assertNotEqual(again["id"], new["id"])

    def test_at_most_three_for_one_ticket_however_often_it_is_tried(self):
        self.set()
        rows = [dict(FOUND, title=f"Fault {n}") for n in range(9)]
        done, new = self.work(rows)
        self.assertEqual((len(new), self.ignored()), (3, ["too_many_notices"]))
        self.assertEqual(ticket_notice.offer(self.c, done), {})
        ticket_notice.take(self.c, done, "external", json.dumps(dict(noticed=rows[5:])))
        self.assertEqual(len(ticket_notice._open(self.c, done)), 3)

    def test_a_bad_list_never_harms_the_work(self):
        self.set()
        secret = "gh" + "p_" + "a" * 36
        bad = ["no list", [7], [dict(title="x")], [dict(FOUND, authorized=True)], [dict(FOUND, scope=["app/**"])], [dict(FOUND, title="  ")],
               [dict(FOUND, title="?!")], [dict(FOUND, title="x" * 121)], [dict(FOUND, problem=None)],
               [dict(FOUND, problem="-----BEGIN RSA " + "PRIVATE KEY-----\n" + secret)]]
        for rows in bad:
            self.assertEqual(self.work(rows)[1], [], rows)
        self.assertEqual(self.ignored(), ["invalid_notice"] * (len(bad) - 1) + ["notice_holds_credential"])
        self.assertNotIn(secret, json.dumps([self.c.all("ticket"), [r[0] for r in self.c.db.execute("SELECT data FROM events")]]))

    def test_a_key_in_the_source_is_worth_a_ticket_that_does_not_repeat_it(self):
        self.set()
        keys = ["gh" + "p_" + "a" * 36, "hunter2" + "x", "sk" + "_live_" + "a1" * 9, "AK" + "IA" + "B" * 16]
        _, (new,) = self.work([dict(title=f"A key {keys[0]} is in the page", where="app/config.js",
                                    problem=f"It says password: {keys[1]} and {keys[2]} and {keys[3]}. Anybody can read it.")])
        self.assertEqual(new["title"], "A key [left out] is in the page")
        self.assertIn("It says password: [left out] and [left out] and [left out]. Anybody can read it.", new["instructions"])
        kept = json.dumps([self.c.all("ticket"), [r[0] for r in self.c.db.execute("SELECT data FROM events")]])
        for key in keys:
            self.assertNotIn(key, kept)
        for text, left in (("pass" "word: swordfish is in config.js", "password: [left out] is in config.js"),
                           ('DB_PASS' 'WORD="letmein"', 'DB_PASSWORD="[left out]"'), ("Reset password: the link is broken", None),
                           ("The password field has no label", None), ("pass" "code=0000", "passcode=[left out]")):
            self.assertEqual(ticket_notice._hidden(text), left or text)

    def test_what_a_strangers_ticket_led_to_waits_for_its_own_yes(self):
        self.set()
        with patch.object(ticket_start, "origin", return_value="outside"):
            _, (new,) = self.work([FOUND])
        self.assertEqual(self.why(new), ["authorization"])
        self.c.call("ticket.revise", dict(ticket=new["id"], expected=new["rev"], changes=dict(authorized=True)))
        self.assertEqual(self.why(self.c.need("ticket", new["id"])), [])

    def test_what_was_done_in_the_tracker_and_is_back_is_reported_again(self):
        self.set()
        closed = dict(github=[(dict(state_reason=None), 1), (dict(state_reason="completed"), 1), (dict(state_reason="not_planned"), 0), (dict(state_reason="duplicate"), 0)],
                      linear=[(dict(type="completed"), 1), (dict(type="canceled"), 0)],
                      jira=[(dict(status="Done", resolution=None), 1), (dict(status="Closed", resolution=dict(name="Fixed")), 1),
                            (dict(status="Done", resolution=dict(name="Won't Do")), 0), (dict(status="Canceled", resolution=None), 0),
                            (dict(status="Canceled", resolution=dict(name="Done")), 0)])
        for provider, ways in closed.items():
            for way, opens in ways:
                with self.subTest(provider=provider, way=way):
                    self.assertEqual(len(self.again(provider, way)), opens)
        # What replaced it or took it out is over too.
        _, (new,) = self.work([dict(FOUND, title="Fax")])
        self.c.put("ticket", new["id"], dict(new, state="superseded"))
        self.assertEqual(len(self.work([dict(FOUND, title="Fax")])[1]), 1)

    def again(self, provider, way):
        """A ticket from the tracker was closed there in this way. Then an agent notices the same fault."""
        self.key = getattr(self, "key", 0) + 1
        title, at = f"Fault {self.key} is back", "2027-01-01T00:00:00.000Z"
        for shut in (False, True):
            page = dict(
                github=[dict(number=self.key, updated_at=at, title=title, body="", state="closed" if shut else "open", labels=[],
                             user=dict(login="sam"), author_association="MEMBER", **(way if shut else {}))],
                linear=dict(data=dict(team=dict(defaultIssueState=dict(name="Todo"), issues=dict(pageInfo=dict(hasNextPage=False, endCursor=None), nodes=[
                    dict(id=str(self.key), updatedAt=at, title=title, description="", priority=1, externalUserCreator=None,
                         state=dict(name="Any", type=way.get("type") if shut else "started"))])))),
                jira=dict(isLast=True, issues=[dict(key="S-" + str(self.key), fields=dict(
                    updated=at, summary=title, description=None, priority=None, creator=None, reporter=None,
                    status=dict(name=way.get("status") if shut else "Any", statusCategory=dict(key="done" if shut else "new")),
                    resolution=way.get("resolution") if shut else None))]))[provider]
            if not shut:  # A project has one tracker. Each way gets its own.
                p = self.c.need("project", "shop")
                self.c.put("project", "shop", {k: v for k, v in p.items() if k != "tracker"})
                self.c.call("integrations.configure", dict(
                    project="shop", id=f"way{self.key}", provider=provider, origin="https://example.invalid", consent=True, hosted=True,
                    target=f"team/project{self.key}" if provider == "github" else "team", actions=["sync"]))
            at = "2027-01-02T00:00:00.000Z"
            with patch.object(signals, "http", return_value=page):
                self.assertTrue(self.c.call("integrations.sync", dict(id=f"way{self.key}"))["complete"])
        t, = (t for t in self.c.all("ticket") if t["title"] == title)
        self.assertTrue(t["external_closed"])
        before = len(self.c.all("ticket"))
        other = self.ticket()
        ticket_notice.take(self.c, other, "external", json.dumps(dict(noticed=[dict(FOUND, title=title)])))
        return self.c.all("ticket")[before + 1:]

    def test_an_agent_that_answers_with_edits_puts_both_in_one_object(self):
        self.set()
        told = ticket_notice.offer(self.c, self.ticket(), edits=True)["notice"]
        self.assertIn('to the same JSON object, after "edits": "noticed": [{"title"', told)
        self.assertNotIn("End your last message", told)
        # An agent that sends two objects all the same loses neither.
        two = json.dumps(dict(result=json.dumps(dict(edits=[])) + "\n\n" + json.dumps(dict(noticed=[FOUND]))))
        self.assertEqual(ticket_notice.read("claude", two), [FOUND])
        with self.assertRaises(core.Error):  # No edits at all is still no result.
            response_edits.apply("claude", two, dict(files={}), {})

    def test_nobody_is_told_where_the_owner_approves_each_ticket(self):
        _, new = self.work([FOUND], authorized=True)
        self.assertEqual((new, json.loads(self.told.read_text())), ([], None))
        self.set("chosen", ready=["Ready"])
        _, (new,) = self.work([FOUND], authorized=True)
        self.assertEqual(self.why(new), ["authorization", "start_not_chosen"])

    def test_the_last_message_of_each_kind_of_agent(self):
        say = json.dumps(dict(noticed=[FOUND]))
        def codex(*texts):
            rows = [dict(type="item.completed", item=dict(type="agent_message", text=x)) for x in texts]
            return "\n".join(json.dumps(r) for r in [*rows, dict(type="turn.completed")]).encode()
        claude = lambda text: json.dumps(dict(type="result", result=text)).encode()
        for text in (say, "Done. I changed one file.\n\n" + say, "Done.\n```json\n" + say + "\n```\n", json.dumps(dict(edits=[], noticed=[FOUND]))):
            self.assertEqual(ticket_notice.read("codex", codex("I start with {\"noticed\": []}", text)), [FOUND])
            self.assertEqual(ticket_notice.read("claude", claude(text)), [FOUND])
        for text in ("Done.", "", '["noticed"]', '{"edits": []}'):
            self.assertEqual(ticket_notice.read("codex", codex(say, text)), [])
            self.assertEqual(ticket_notice.read("claude", claude(text)), [])
        self.assertEqual(ticket_notice.read("claude", b'{"type": "result"}'), [])


def load_tests(loader, *_):
    return loader.loadTestsFromTestCase(Notice)


if __name__ == "__main__":
    unittest.main()
