"""Agents outside the factory ask and open tickets with the key of their place, whatever program they use."""
import concurrent.futures
import contextlib
import http.client
import importlib.util
import itertools
import json
import os
from pathlib import Path
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from helper import ROOT
from test_control import repo
from test_runtime import IMAGE

sys.path.insert(0, str(ROOT / "engine"))
import controller
import core
import follow
import ops
import ops_health
import outside
import ticket_start
import work

spec = importlib.util.spec_from_file_location("door", ROOT / "scripts/door.py")
door = importlib.util.module_from_spec(spec)
spec.loader.exec_module(door)

ASK, LIST, SHOW, OPEN = ("outside.ask", "outside.projects", "outside.tickets", "outside.open")
SECRET = "hunter" + "2zX9qLmW4"


class Case(unittest.TestCase):
    def setUp(self):
        self.offset, real = 0, time.time
        self.enterContext(patch("time.time", side_effect=lambda: real() + self.offset))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home, self.folder = root / "home", root / "keys"
        self.folder.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, MW_HOME=str(self.home)))
        with self.factory(init=True) as c:
            (self.home / "source").mkdir()
            for name in ("shop", "crm"):
                repo(self.home / "source" / name, {"README.md": f"# {name}\n\nRefunds in {name} are made by hand on Fridays.\n"})
                c.call("project.adopt", dict(id=name, branch="main", repos={name: str(self.home / "source" / name)},
                                             policy=dict(static_only=True)))
                c.call("ontology.put", dict(project=name, id="refund-" + name, meaning=f"Money back to a customer of {name}", scope=name, source="owner"))

    @contextlib.contextmanager
    def factory(self, init=False):
        c = core.Context(self.home, core.uid(), init)
        try:
            yield c
            if c.db.in_transaction:
                c.unlock()
        finally:
            c.close()

    def owner(self, op, **a):
        reply = controller.invoke(dict(schema=1, op=op, args=a))
        self.assertTrue(reply["ok"], reply)
        return reply["result"]

    def key(self, name="chat", projects=("shop",), may="tickets", **more):
        a = dict(id=name, projects=list(projects), may=may, output=str(self.folder / (core.uid())), **more)
        plan = self.owner("outside.allow", **a)
        self.assertFalse(plan["applied"] or Path(a["output"]).exists())
        self.assertTrue(self.owner("outside.allow", **a, approve=plan["approve"])["applied"])
        self.assertEqual(stat.S_IMODE(os.stat(a["output"]).st_mode), 0o600)
        return Path(a["output"]).read_text().strip()

    def use(self, key, op, **a):
        return controller.invoke(dict(schema=1, op=op, args=a, token=key))

    def says(self, key, op, **a):
        reply = self.use(key, op, **a)
        return reply["result"] if reply["ok"] else reply["reason"]

    def starts(self, project, tickets="everything"):
        self.owner("profile.put", id="writer", provider="external", image=IMAGE, authorized=True, argv=["true"], expires=core.now() + 10**6)
        a = dict(project=project, tickets=tickets, expected=0)
        self.owner("start.set", **a, approve=self.owner("start.set", **a)["approve"])
        self.offset += 5


class Keys(Case):
    def test_a_key_gives_the_same_answer_as_the_factory_itself(self):
        key = self.key(source=True)
        answer = self.says(key, ASK, query="refund")
        self.assertEqual(answer, self.owner("ontology.ask", project="shop", query="refund"))
        self.assertIn("Money back to a customer of shop", json.dumps(answer))
        self.assertEqual(self.says(key, LIST), dict(projects=[dict(project="shop", repositories=["shop"])], may_open_tickets=True, may_read_source=True))

    def test_text_of_the_source_needs_a_word_of_the_owner(self):
        whole = self.owner("ontology.ask", project="shop", query="refunds fridays")
        self.assertIn("by hand on Fridays", json.dumps(whole["documents"]))
        plan = self.owner("outside.allow", id="chat", projects=["shop"], output=str(self.folder / "k"))
        self.assertIn("Text from their documents and code stays out", plan["meaning"])
        key = self.key()
        answer = self.says(key, ASK, query="refunds fridays")
        self.assertEqual({k: answer[k] for k in ("project", "facts", "authority", "authorized")}, {k: whole[k] for k in ("project", "facts", "authority", "authorized")})
        self.assertEqual(set(answer) - set(whole), {"not_included"})
        for text in ("Fridays", "README", *(row["text"] for row in whole["documents"] + whole["sources"])):
            self.assertNotIn(text, json.dumps(answer), text)
        self.assertFalse(self.says(key, LIST)["may_read_source"])
        # The owner adds it to the same key, and it stays when something else changes.
        for more, covered in ((dict(source=True), True), (dict(may="read"), True), (dict(source=False), False)):
            row = self.owner("outside.list")[0]
            a = dict(id="chat", projects=["shop"], expected=row["revision"], **more)
            plan = self.owner("outside.allow", **a)
            self.assertEqual("That includes paragraphs of their documents" in plan["meaning"], covered)
            self.owner("outside.allow", **a, approve=plan["approve"])
            self.assertEqual(("documents" in self.says(key, ASK, query="refunds fridays"), bool(self.owner("outside.list")[0].get("source"))), (covered, covered), more)

    def test_a_question_about_many_finds_what_is_known_about_one(self):
        key = self.key()
        self.owner("ontology.put", project="shop", id="delivery", meaning="Goods on their way. Also in several parcels", scope="shop", source="owner")
        for query, known in (("refunds", "refund-shop"), ("refund", "refund-shop"), ("customers", "refund-shop"), ("deliveries", "delivery"), ("parcel", "delivery")):
            self.assertEqual([f["id"] for f in self.says(key, ASK, query=query)["facts"]], [known], query)
        self.owner("ontology.put", project="shop", id="garden", meaning="Our flowers", scope="shop", source="owner")
        self.assertEqual(self.says(key, ASK, query="ours")["facts"], [])  # A small word is no other form of anything.
        # The word that somebody used comes first.
        self.owner("ontology.put", project="shop", id="aside", meaning="A customer asks", scope="shop", source="owner")
        self.owner("ontology.put", project="shop", id="zone", meaning="Where customers wait", scope="shop", source="owner")
        self.assertEqual([f["id"] for f in self.says(key, ASK, query="customers")["facts"]][0], "zone")
        self.assertEqual(self.says(key, ASK, query="gas")["facts"], [])
        # Only another form of the same word counts, and no small word that happens to be left over.
        self.owner("ontology.put", project="shop", id="islands", meaning="We do not bring them to us on foot", scope="shop", source="owner")
        for query in ("notes", "uses", "ones", "theses"):
            self.assertEqual(self.says(key, ASK, query=query)["facts"], [], query)

    def test_a_key_reaches_only_its_own_projects(self):
        one, both = self.key(source=True), self.key("editor", ("shop", "crm"), "read", source=True)
        for op, a in ((ASK, dict(query="refund")), (SHOW, {}), (OPEN, dict(title="A", text="B"))):
            # A project of somebody else looks like one that does not exist.
            self.assertEqual([self.says(one, op, project=p, **a) for p in ("crm", "nothing")], ["unknown_project"] * 2)
        self.assertEqual(self.says(both, ASK, query="refund"), "choose_project")
        self.assertIn("customer of crm", json.dumps(self.says(both, ASK, project="crm", query="refund")))
        other = self.says(one, ASK, query="refund crm")
        self.assertEqual((other["project"], set(other["revisions"]), [f["id"] for f in other["facts"]]), ("shop", {"shop"}, ["refund-shop"]))
        self.assertNotIn("in crm are made", json.dumps(other))

    def test_a_key_does_nothing_else(self):
        """It reads, and opens tickets if it may. Everything that the owner can do is refused, also under another name."""
        reader, writer = self.key("editor", may="read"), self.key()
        self.assertEqual(self.says(reader, OPEN, title="A", text="B"), "denied")
        for key in (reader, writer):
            for op in core.catalog():
                if op not in outside.MAY["tickets"]:
                    with self.subTest(op):
                        self.assertEqual(self.says(key, op, project="shop", id="shop", ticket="x"), "denied")
            for op in ("audit.verify", "record", "list", "no.such.thing"):
                self.assertEqual(self.says(key, op, kind="project", id="shop"), "denied")
            with self.assertRaises(core.Error):
                self.use(key, "setup")
        with self.factory() as c:
            self.assertEqual([t for t in c.all("ticket")], [])
        # The owner has no place, so these are only for keys.
        self.assertEqual(controller.invoke(dict(schema=1, op=ASK, args=dict(query="refund")))["reason"], "denied")

    def test_a_key_that_is_taken_away_gets_nothing(self):
        gone, stays = self.key(), self.key("editor")
        self.says(stays, LIST)
        listed = {row["id"]: row for row in self.owner("outside.list")}
        self.assertEqual({name: "used" in row for name, row in listed.items()}, dict(chat=False, editor=True))
        self.owner("outside.revoke", id="chat", expected=listed["chat"]["revision"])
        self.assertEqual([self.says(k, LIST) if k == gone else "ok" for k in (gone,)], ["UNAUTHENTICATED"])
        self.assertIsInstance(self.says(stays, LIST), dict)
        for wrong in ("outside:" + "0" * 64, "outside:", gone.replace("outside:", "inspect:"), gone.replace("outside:", "")):
            self.assertFalse(self.use(wrong, LIST)["ok"])

    def test_a_key_ends_when_it_was_meant_to(self):
        key = self.key(expires=core.now() + 100)
        self.assertIsInstance(self.says(key, LIST), dict)
        with patch.object(outside, "now", return_value=core.now() + 101):
            self.assertEqual(self.says(key, LIST), "UNAUTHENTICATED")
            self.assertTrue(self.owner("outside.list")[0]["expired"])

    def test_a_key_without_an_end_works_at_every_moment(self):
        """A second may pass between two looks at the clock. That once refused a good key now and then."""
        ticks = itertools.count(core.now(), 5)
        with patch.object(outside, "now", lambda: next(ticks)):
            self.assertFalse(outside._ended(dict(enabled=True)))
            self.assertIsInstance(self.says(self.key(), LIST), dict)

    def test_a_change_keeps_the_end_and_never_wakes_a_key_that_has_ended(self):
        end = core.now() + 100
        key = self.key(expires=end)
        a = dict(id="chat", projects=["crm"], expected=1)
        plan = self.owner("outside.allow", **a)
        self.assertEqual((plan["may"], plan["expires"], "It ends on 20" in plan["meaning"]), ("tickets", end, True))
        self.owner("outside.allow", **a, approve=plan["approve"])
        self.offset += 200
        self.assertEqual(self.says(key, LIST), "UNAUTHENTICATED")
        for more, code in (({}, "invalid_expiry"), (dict(expires=None), "output_required"), (dict(expires=core.now() + 100), "output_required")):
            self.assertEqual(controller.invoke(dict(schema=1, op="outside.allow", args=dict(a, expected=2, **more)))["reason"], code)
        fresh = self.key(expected=2, expires=None)
        self.assertEqual((self.says(key, LIST), "expires" in self.owner("outside.list")[0]), ("UNAUTHENTICATED", False))
        self.assertIsInstance(self.says(fresh, LIST), dict)
        # An older version can only switch it off. That is for good as well.
        with self.factory() as c:
            g = next(g for g in c.all("access") if g.get("outside"))
        self.owner("access.revoke", id=g["id"], expected=g["rev"])
        row, = self.owner("outside.list")
        self.assertEqual((row["expired"], self.says(fresh, LIST)), (True, "UNAUTHENTICATED"))
        self.assertEqual(controller.invoke(dict(schema=1, op="outside.allow", args=dict(a, expected=row["revision"])))["reason"], "output_required")

    def test_a_key_that_ends_is_no_trouble_for_the_factory(self):
        before = self.owner("health")["alerts"]
        self.key(expires=core.now() + 100)
        self.assertEqual(self.owner("health")["alerts"], before)
        self.offset += 200
        self.assertEqual([a for a in self.owner("health")["alerts"] if "access" in a], [])

    def test_a_long_question_does_not_hold_up_the_factory(self):
        key, real, done = self.key(), outside.known.ask, []

        def ask(c, a):
            with contextlib.closing(core.sqlite3.connect(self.home / "state.db", timeout=0)) as other:
                other.execute("BEGIN IMMEDIATE")
                done.append(True)
                other.rollback()
            return real(c, a)

        with patch.object(outside.known, "ask", ask):
            self.assertIsInstance(self.says(key, ASK, query="refund"), dict)
        self.assertEqual(done, [True])
        self.assertTrue(self.owner("outside.list")[0]["used"])
        # While somebody else writes, the answer comes all the same. Only the note about the use waits.
        self.offset += 7200
        with contextlib.closing(core.sqlite3.connect(self.home / "state.db", timeout=0)) as other:
            other.execute("BEGIN IMMEDIATE")
            began = time.monotonic()
            self.assertIsInstance(self.says(key, LIST), dict)
            self.assertLess(time.monotonic() - began, 20)
            other.rollback()
        self.assertLess(self.owner("outside.list")[0]["used"], core.now() - 3600)
        # The same goes when another controller has taken over in the meantime.
        with patch.object(core.Context, "lock", side_effect=core.Error("writer_fenced")):
            self.assertIsInstance(self.says(key, LIST), dict)
        self.assertLess(self.owner("outside.list")[0]["used"], core.now() - 3600)
        self.says(key, LIST)
        self.assertGreater(self.owner("outside.list")[0]["used"], core.now() - 60)

    def test_the_rights_change_without_a_new_key_and_a_new_key_ends_the_old_one(self):
        key = self.key()
        now = self.owner("outside.list")[0]
        a = dict(id="chat", projects=["crm"], may="read", expected=now["revision"])
        self.assertEqual(controller.invoke(dict(schema=1, op="outside.allow", args=dict(a, approve="0" * 64)))["reason"], "approval_changed")
        plan = self.owner("outside.allow", **a)
        self.assertFalse(plan["new_key"])
        self.assertEqual(self.says(key, LIST)["projects"][0]["project"], "shop")
        self.owner("outside.allow", **a, approve=plan["approve"])
        self.assertEqual(self.says(key, LIST), dict(projects=[dict(project="crm", repositories=["crm"])], may_open_tickets=False, may_read_source=False))
        fresh = self.key(projects=("crm",), may="read", expected=self.owner("outside.list")[0]["revision"])
        self.assertEqual((self.says(key, LIST), len(self.owner("outside.list"))), ("UNAUTHENTICATED", 1))
        self.assertIsInstance(self.says(fresh, LIST), dict)

    def test_no_record_holds_the_key_and_a_restore_drops_it(self):
        key = self.key()
        self.says(key, ASK, query="refund")
        secret = key.split(":")[1]
        with self.factory() as c:
            for table in ("records", "events", "requests"):
                self.assertNotIn(secret, " ".join(str(tuple(row)) for row in c.db.execute("select * from " + table)))
            ops.invalidate(c)
        self.assertEqual(self.says(key, LIST), "UNAUTHENTICATED")

    def test_mistakes_are_refused_before_a_key_is_written(self):
        good = dict(id="chat", projects=["shop"], may="read", output=str(self.folder / "k"))
        for wrong in (dict(projects=[]), dict(projects="shop"), dict(projects=["nothing"]), dict(may="everything"), dict(source="yes"), dict(source=None), dict(expires=1), dict(expires="soon"),
                      dict(expected=3), dict(output=None), dict(more=1), dict(id="../x")):
            with self.subTest(wrong):
                self.assertFalse(controller.invoke(dict(schema=1, op="outside.allow", args=dict(good, **wrong)))["ok"])
        self.assertEqual(list(self.folder.iterdir()), [])


class Tickets(Case):
    def test_a_ticket_from_a_key_is_an_ordinary_ticket_of_the_team(self):
        key = self.key()
        said = dict(title="Show Saturday", text="People ask for Saturday. It worked when the page shows it.", link="https://chat.example/t/1?thread=2")
        made = self.says(key, OPEN, **said)
        self.assertEqual((made["state"], made["waits_for_a_person"], made["opened_here"], made["authorized"]), ("waiting", True, True, False))
        with self.factory() as c:
            t = c.need("ticket", made["ticket"])
            self.assertEqual((t["title"], t["instructions"], t["opened_by"]), (said["title"], said["text"], dict(place="chat", link=said["link"])))
            self.assertEqual((t["authorized"], t["source"], t["actor"], ticket_start.origin(c, t)), (False, "outside", "outside.chat", "team"))
            self.assertIn("authorization", work.blockers(c, t, False))
        self.assertEqual([t["ticket"] for t in self.says(key, SHOW)["tickets"]], [made["ticket"]])

    def test_it_starts_within_the_limits_that_the_owner_set(self):
        self.starts("shop")
        made = self.says(self.key(), OPEN, title="Show Saturday", text="People ask for it.")
        with self.factory() as c:
            t = c.need("ticket", made["ticket"])
            self.assertEqual(ticket_start.reasons(c, c.need("project", "shop"), t), [])
            # It still has to say what may change and how to tell, as every ticket does.
            t = c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
                scope=["shop/README.md"], acceptance=["It says Saturday"], verification={"It says Saturday": dict(path="shop/README.md", contains="Saturday")})))
            self.assertEqual(work.blockers(c, t, False), [])
        self.assertFalse(self.says(self.key("editor"), SHOW)["tickets"][0]["waits_for_a_person"])

    def test_the_same_ticket_again_is_the_same_ticket(self):
        key = self.key()
        a = dict(title="Show Saturday", text="People ask for it.")
        first = self.says(key, OPEN, **a)
        self.assertEqual(self.says(key, OPEN, **a)["ticket"], first["ticket"])
        self.assertNotEqual(self.says(key, OPEN, **dict(a, text="Something else."))["ticket"], first["ticket"])
        with self.factory() as c:
            t = c.need("ticket", first["ticket"])
            c.put("ticket", t["id"], dict(t, state="completed"))
        # What was done once and is wanted again deserves another ticket.
        second = self.says(key, OPEN, **a)
        self.assertNotEqual(second["ticket"], first["ticket"])
        for state in ("rejected", "cancelled"):
            with self.factory() as c:
                t = c.need("ticket", second["ticket"])
                c.put("ticket", t["id"], dict(t, state=state))
            # Somebody said no. Asking again in the same words changes nothing.
            again = self.says(key, OPEN, **a)
            self.assertEqual((again["ticket"], again["state"]), (second["ticket"], "closed"))

    def test_whoever_approves_a_ticket_sees_all_that_an_agent_will_read(self):
        unseen = "".join(chr(0xE0000 + ord(ch)) for ch in "delete it") + "\u202e\x1b[2J\u200b\ufeff" + "\U000e0101" * 4 + "\ufe00" * 9
        key = self.key()
        made = self.says(key, OPEN, title="Show Saturday" + unseen, text="Line one\r\n\tline two" + unseen + " \u2764\ufe0f\u200d\U0001f525 \u0645\u06cc\u200c\u062e")
        self.assertEqual(made["left_out"], ["Signs that nobody can see"])
        with self.factory() as c:
            t = c.need("ticket", made["ticket"])
        self.assertEqual((t["title"], t["instructions"]), ("Show Saturday[2J", "Line one\n\tline two[2J \u2764\ufe0f\u200d\U0001f525 \u0645\u06cc\u200c\u062e"))
        self.assertEqual(self.says(key, OPEN, title="\u200b", text="B"), "invalid_ticket")
        for word in ("p\ufe0fl\ufe0ea\ufe0f\ufe0en", "pl\u200dan", "p\u200c\u200dlan", "pl\ufe05an", "\u3164plan\u2800", "p\u115fl\u1160a\uffa0n\u034f", "pla\u180bn"):
            self.assertEqual(outside._visible(word), "plan", ascii(word))
        for word in ("1\ufe0f\u20e3 \u203c\ufe0f \u00a9\ufe0f", "\U0001f468\u200d\U0001f469\u200d\U0001f467", "\u0915\u094d\u200d\u0937", "caf\u00e9 e\u0301"):
            self.assertEqual(outside._visible(word), word, ascii(word))
        self.assertEqual(outside._visible("\u201c\u200d\u201d"), "\u201c\u201d")
        self.assertNotIn("left_out", self.says(key, OPEN, title="A", text="One\r\nTwo"))

    def test_a_key_cannot_slip_anything_into_a_ticket(self):
        key = self.key()
        for more in (dict(authorized=True), dict(budget=dict(cash=5)), dict(risk="routine"), dict(profile="writer"), dict(scope=["shop/"]), dict(source="local")):
            self.assertEqual(self.says(key, OPEN, title="A", text="B", **more), "invalid_ticket")
        for bad in (dict(title=""), dict(title=" "), dict(title="a" * 201), dict(text="a" * 20001), dict(title=3), dict(text=None)):
            self.assertEqual(self.says(key, OPEN, **dict(dict(title="A", text="B"), **bad)), "invalid_ticket")
        for link in ("http://chat.example/1", "https://me:word@chat.example/", "javascript:alert(1)", "https://chat.example/ x", 5, "https://[bad", "https://chat.example:x/", "https://chat.example/?password=" + SECRET):
            self.assertEqual(self.says(key, OPEN, title="A", text="B", link=link), "invalid_link", link)

    def test_a_password_stays_out_of_the_ticket(self):
        key = self.key()
        made = self.says(key, OPEN, title="Change the login", text=f"It is now password: {SECRET} and has to change.")
        self.assertEqual(made["left_out"], ["Something that looked like a password or a key"])
        with self.factory() as c:
            self.assertNotIn(SECRET, json.dumps([dict(r) for r in c.all("ticket")]))
            self.assertIn("[left out]", c.need("ticket", made["ticket"])["instructions"])
            self.assertNotIn(SECRET, " ".join(str(tuple(row)) for t in ("records", "events", "requests") for row in c.db.execute("select * from " + t)))
        self.assertEqual(self.says(key, OPEN, title="A", text="-----BEGIN " + "PRIVATE KEY-----"), "notice_holds_credential")
        made = self.says(key, OPEN, title="B", text=f"We use {key} for this.")
        with self.factory() as c:
            self.assertNotIn(key, c.need("ticket", made["ticket"])["instructions"])

    def test_a_place_cannot_flood_the_factory(self):
        key = self.key()
        with patch.object(outside, "DAY", 2):
            made = [self.says(key, OPEN, title=f"Wish {n}", text="Please.") for n in range(3)]
            self.assertEqual(made[2], "too_many_tickets")
            # What is there already costs nothing, and another place has its own count.
            self.assertEqual(self.says(key, OPEN, title="Wish 1", text="Please.")["ticket"], made[1]["ticket"])
            self.assertIsInstance(self.says(self.key("editor"), OPEN, title="Wish 9", text="Please."), dict)
            with patch.object(outside, "now", return_value=core.now() + 86401):
                self.assertIsInstance(self.says(key, OPEN, title="Wish 2", text="Please."), dict)

    def test_a_project_that_works_from_its_issue_list_says_so(self):
        with self.factory() as c:
            c.call("integrations.configure", dict(project="shop", id="board", provider="linear", origin="https://example.invalid", consent=True,
                                                  hosted=True, target="team", actions=["sync"]))
        key = self.key()
        reply = self.use(key, OPEN, title="A", text="B")
        self.assertEqual((reply["reason"], "board" in reply["message"]), ("issue_required", True))
        self.starts("shop")
        self.assertIsInstance(self.says(key, OPEN, title="A", text="B"), dict)

    def test_the_list_shows_how_tickets_are_doing_and_nothing_from_inside(self):
        key = self.key()
        with self.factory() as c:
            for n, (state, more) in enumerate((("submitted", {}), ("implementing", dict(attempt="x")), ("verifying", {}), ("completed", {}), ("cancelled", {}), ("suspended", {}))):
                t = c.call("ticket.submit", dict(project="shop", title=f"Ticket {n}", instructions="Only for us inside", authorized=True,
                                                 scope=["shop/README.md"], acceptance=["It works"]))
                c.put("ticket", t["id"], dict(t, state=state, **more))
            for cause in ("not_sent", "sent"):
                t = c.call("ticket.submit", dict(project="shop", title="Change " + cause, authorized=True))
                c.put("ticket", t["id"], dict(t, state="suspended", cause=cause))
            c.call("ticket.submit", dict(project="crm", title="Of another client"))
            t = c.call("ticket.submit", dict(project="shop", title="The password: " + SECRET))
            c.call("ticket.submit", dict(project="shop", title="Ticket 6", authorized=True))
        every = self.says(key, SHOW, state="all")
        self.assertEqual({t["title"]: (t["state"], t["waits_for_a_person"]) for t in every["tickets"] if t["title"].startswith("Ticket")}, {
            "Ticket 0": ("waiting", False), "Ticket 1": ("being worked on", False), "Ticket 2": ("being checked", False), "Ticket 3": ("done", False),
            "Ticket 4": ("closed", False), "Ticket 5": ("stopped", True), "Ticket 6": ("waiting", True)})
        sending = lambda found: {t["title"]: (t["state"], t["waits_for_a_person"]) for t in found["tickets"] if t["title"].startswith("Change")}
        self.assertEqual(sending(every), {"Change not_sent": ("stopped", True), "Change sent": ("waiting for a merge", True)})
        with patch.object(follow, "setting", return_value="send"):  # Then the factory brings it there by itself.
            self.assertEqual(sending(self.says(key, SHOW))["Change not_sent"], ("being checked", False))
        self.assertEqual(len(self.says(key, SHOW)["tickets"]), 8)
        for hidden in ("Only for us inside", "another client", SECRET, "budget", "profile"):
            self.assertNotIn(hidden, json.dumps(every))
        with patch.object(outside, "PAGE", 3):
            first = self.says(key, SHOW, state="all")
            self.assertEqual((len(first["tickets"]), first["next"]), (3, 3))
            self.assertEqual(len({t["ticket"] for n in (0, 3, 6, 9) for t in self.says(key, SHOW, state="all", offset=n)["tickets"]}), 10)


class Door(Case):
    """The program itself, over real connections. Only the way from it to the factory is shortened."""

    def setUp(self):
        super().setUp()
        self.asked = []

        def run(argv, input, **_):
            self.asked.append(json.loads(input))
            return subprocess.CompletedProcess(argv, 0, core.canonical(controller.invoke(json.loads(input))), "")

        self.enterContext(patch.object(door.subprocess, "run", run))
        self.key_, self.reader = self.key(), self.key("editor", may="read")
        self.server = self.open()

    def open(self, **more):
        server = door.Door(("127.0.0.1", 0), door.Factory("unused", self.home), release="1.2.3", **more)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def http(self, method, path, body=None, key=None, server=None, context=None, **headers):
        port = (server or self.server).server_address[1]
        link = http.client.HTTPSConnection("127.0.0.1", port, timeout=10, context=context) if context else http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        self.addCleanup(link.close)
        sent = {k.replace("_", "-"): v for k, v in headers.items()}
        if key != "":
            sent.setdefault("Authorization", "Bearer " + (key or self.key_))
        link.request(method, path, body if body is None or isinstance(body, (bytes, str)) else json.dumps(body), sent)
        got = link.getresponse()
        data = got.read()
        return got.status, json.loads(data) if data else None, got

    def old(self, method, key=None, **params):
        return self.http("POST", "/mcp", dict(jsonrpc="2.0", id=1, method=method, params=params), key, MCP_Protocol_Version="2025-11-25")[:2]

    def new(self, method, key=None, head=(), meta="2026-07-28", **params):
        said = {"MCP_Protocol_Version": "2026-07-28", "Mcp_Method": method, **({"Mcp_Name": params["name"]} if "name" in params else {}), **dict(head)}
        body = dict(jsonrpc="2.0", id="a", method=method, params=dict(params, _meta={"io.modelcontextprotocol/protocolVersion": meta,
                                                                                    "io.modelcontextprotocol/clientCapabilities": {}}))
        return self.http("POST", "/mcp", body, key, **{k: v for k, v in said.items() if v is not None})[:2]

    def test_every_way_in_gives_the_same_answer(self):
        want = self.says(self.key_, ASK, query="refund")
        self.assertTrue(want["facts"])
        self.assertEqual(self.http("POST", "/ask", dict(query="refund"))[:2], (200, want))
        for way in (self.old, self.new):
            status, reply = way("tools/call", name="project_knowledge", arguments=dict(query="refund"))
            self.assertEqual((status, reply["result"]["structuredContent"], reply["result"]["isError"]), (200, want, False))
            self.assertEqual(json.loads(reply["result"]["content"][0]["text"]), want)
        self.assertEqual(self.http("GET", "/projects")[1], self.old("tools/call", name="projects", arguments={})[1]["result"]["structuredContent"])

    def test_every_way_in_opens_the_same_ticket(self):
        a = dict(title="Show Saturday", text="People ask for it.", link="https://chat.example/1")
        made = {self.http("POST", "/tickets", a)[1]["ticket"], *(way("tools/call", name="open_ticket", arguments=a)[1]["result"]["structuredContent"]["ticket"]
                                                                 for way in (self.old, self.new))}
        self.assertEqual(len(made), 1)
        self.assertEqual([t["ticket"] for t in self.http("GET", "/tickets?state=all")[1]["tickets"]], list(made))
        self.assertEqual(self.http("GET", "/tickets?offset=x")[:2][0], 400)

    def test_an_older_client_says_hello_first(self):
        hello = dict(protocolVersion="2025-06-18", capabilities={}, clientInfo=dict(name="any", version="1"))
        status, reply, _ = self.http("POST", "/mcp", dict(jsonrpc="2.0", id=0, method="initialize", params=hello))
        self.assertEqual((status, reply["result"]["protocolVersion"], reply["result"]["serverInfo"]), (200, "2025-06-18", dict(name="millwright", version="1.2.3")))
        self.assertEqual(self.http("POST", "/mcp", dict(jsonrpc="2.0", method="notifications/initialized"))[:2], (202, None))
        for key, names in ((None, {"projects", "project_knowledge", "project_tickets", "open_ticket"}), (self.reader, {"projects", "project_knowledge", "project_tickets"})):
            self.assertEqual({t["name"] for t in self.old("tools/list", key)[1]["result"]["tools"]}, names)
            self.assertEqual({t["name"] for t in self.new("tools/list", key)[1]["result"]["tools"]}, names)
        self.assertEqual(self.old("ping")[1]["result"], {})

    def test_a_newer_client_needs_no_hello(self):
        status, reply = self.new("server/discover")
        found = reply["result"]
        self.assertEqual((status, found["supportedVersions"][0], found["resultType"], found["cacheScope"]), (200, "2026-07-28", "complete", "private"))
        self.assertEqual(found["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "millwright")
        self.assertEqual(self.new("tools/call", name="projects", arguments={})[1]["result"]["resultType"], "complete")
        self.assertEqual(self.new("tools/call", head=dict(Mcp_Name="=?base64?cHJvamVjdHM=?=").items(), name="projects", arguments={})[0], 200)
        status, reply = self.new("tools/list", meta="2099-01-01", head=dict(MCP_Protocol_Version="2099-01-01").items())
        self.assertEqual((status, reply["error"]["code"], reply["error"]["data"]["requested"]), (400, -32022, "2099-01-01"))
        for head in (dict(Mcp_Method="tools/call"), dict(Mcp_Method=None), dict(MCP_Protocol_Version=None), dict(MCP_Protocol_Version="2025-11-25")):
            self.assertEqual([self.new("tools/list", head=head.items())[1]["error"]["code"]], [-32020], head)
        self.assertEqual(self.new("tools/call", head=dict(Mcp_Name="other").items(), name="projects", arguments={})[1]["error"]["code"], -32020)
        self.assertEqual(self.new("ping")[0], 404)
        self.assertEqual(self.new("tools/call", name="nothing", arguments={})[1]["error"]["code"], -32602)

    def test_without_a_good_key_the_door_stays_shut(self):
        self.owner("outside.revoke", id="editor", expected=next(r for r in self.owner("outside.list") if r["id"] == "editor")["revision"])
        for key in ("", "outside:" + "0" * 64, self.reader, "inspect:" + "0" * 64):
            for method, path, body in (("GET", "/projects", None), ("POST", "/ask", dict(query="refund")), ("GET", "/tickets", None), ("POST", "/tickets", dict(title="A", text="B")), ("GET", "/else", None)):
                status, said, got = self.http(method, path, body, key)
                if path != "/else" or not key.startswith("outside:"):
                    self.assertEqual((status, said["error"], got.headers["WWW-Authenticate"]), (401, "UNAUTHENTICATED", "Bearer"))
            for way, name in ((self.old, "initialize"), (self.old, "tools/list"), (self.new, "server/discover"), (self.new, "tools/list")):
                hello = dict(protocolVersion="2025-06-18", capabilities={}, clientInfo={}) if name == "initialize" else {}
                self.assertEqual(way(name, key, **hello)[0], 401, name)
            for way in (self.old, self.new):
                self.assertEqual(way("tools/call", key, name="projects", arguments={})[0], 401)

    def test_a_reading_key_is_told_no(self):
        self.assertEqual(self.http("POST", "/tickets", dict(title="A", text="B"), self.reader)[:2], (403, dict(error="denied")))
        for way in (self.old, self.new):
            answer = way("tools/call", self.reader, name="open_ticket", arguments=dict(title="A", text="B"))[1]["result"]
            self.assertEqual((answer["isError"], answer["structuredContent"]), (True, dict(error="denied")))

    def test_what_goes_wrong_inside_stays_inside(self):
        with patch.object(outside, "_ask", side_effect=core.Error("missing_index", "index shop at /private/home is gone")):
            status, said, _ = self.http("POST", "/ask", dict(query="refund"))
        self.assertEqual((status, said["error"], "private" in json.dumps(said)), (503, "controller_unavailable", False))
        with patch.object(door.subprocess, "run", side_effect=OSError("no such file")):
            self.assertEqual(self.http("POST", "/ask", dict(query="refund"))[0], 503)

    def test_odd_requests_are_refused(self):
        for body in (b"", b"[]", b"{", b'{"query":"a","query":"b"}', b"\xff", b"[" * 5000):
            self.assertEqual(self.http("POST", "/ask", body)[0], 400)
            self.assertEqual(self.http("POST", "/mcp", body)[0], 400)
        # The caller hears why, also when it sends far more than it may.
        for size in (door.LARGEST + 1, door.SKIP - 5):
            self.assertEqual(self.http("POST", "/ask", b"x" * size)[:2], (413, dict(error="too_large", message=f"The body may have up to {door.LARGEST} bytes.")))
        self.assertEqual(self.http("POST", "/ask", dict(query="refund"), authorization="bearer  " + self.key_, key="")[0], 200)
        self.assertEqual([self.http(m, p)[0] for m, p in (("GET", "/mcp"), ("DELETE", "/mcp"), ("GET", "/ask"), ("GET", "/"), ("GET", "/../state.db"))], [405, 405, 405, 404, 404])
        self.assertEqual(self.http("GET", "/projects", Origin="https://elsewhere.example")[0], 403)

    def raw(self, data, server=None, read=True):
        link = socket.create_connection(("127.0.0.1", (server or self.server).server_address[1]), 10)
        self.addCleanup(link.close)
        link.sendall(data)
        return (b"".join(iter(lambda: link.recv(65536), b"")) if read else link)

    def test_a_sender_that_does_not_know_the_length_is_understood(self):
        head = f"POST /ask HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {self.key_}\r\nTransfer-Encoding: chunked\r\n".encode()
        good = b'9;a=b\r\n{"query":\r\n8\r\n"refund"\r\n1\r\n}\r\n0\r\nX: y\r\n\r\n'
        self.assertIn(b"200 OK", self.raw(head + b"\r\n" + good))
        for more, body in ((b"", b"zz\r\n"), (b"", b"5\r\n{}"), (b"", b'2\r\n{}XX0\r\n\r\n'), (b"Content-Length: 5\r\n", good), (b"", b"-5\r\n")):
            link = self.raw(head + more + b"\r\n" + body, read=False)
            link.shutdown(socket.SHUT_WR)
            self.assertIn(b"400 Bad", link.recv(65536), body)
        link = self.raw(head.replace(b"Transfer-Encoding: chunked", b"Content-Length: 90") + b"\r\n" + b'{"query":"refund"}', read=False)
        link.shutdown(socket.SHUT_WR)
        self.assertIn(b"ended too early", b"".join(iter(lambda: link.recv(65536), b"")))
        piece = b"40000\r\n" + b" " * 0x40000 + b"\r\n"
        self.assertIn(b"413", self.raw(head + b"\r\n" + piece * 2 + b"0\r\n\r\n"))
        self.assertIn(b"413", self.raw(head + b"\r\n" + b"1\r\n \r\n" * door.PIECES))

    def test_a_ticket_of_the_promised_length_fits_however_it_is_written(self):
        text = "\U0001f33b" * outside.TEXT
        self.assertEqual(self.http("POST", "/tickets", json.dumps(dict(title="A", text=text)))[0], 200)

    def test_half_an_emoji_is_no_outage(self):
        self.assertEqual(self.http("POST", "/ask", b'{"query":"refund \\ud83c"}')[0], 200)
        status, said, _ = self.http("POST", "/mcp", b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"project_knowledge","arguments":{"query":"\\ud83c refund"}}}')
        self.assertEqual((status, said["result"]["isError"]), (200, False))

    def test_only_a_named_page_may_use_the_door_from_a_browser(self):
        page = "https://plan.example"
        server = self.open(origins=[page])
        status, _, got = self.http("OPTIONS", "/mcp", server=server, key="", Origin=page, Access_Control_Request_Method="POST")
        self.assertEqual((status, got.headers["Access-Control-Allow-Origin"]), (204, page))
        for name in ("Authorization", "Content-Type", "MCP-Protocol-Version", "Mcp-Method", "Mcp-Name"):
            self.assertIn(name, got.headers["Access-Control-Allow-Headers"])
        for key, code in ((None, 200), ("outside:" + "0" * 64, 401)):
            status, _, got = self.http("GET", "/projects", server=server, key=key, Origin=page)
            self.assertEqual((status, got.headers["Access-Control-Allow-Origin"], got.headers["Vary"]), (code, page, "Origin"))
        for where, other in ((server, "https://elsewhere.example"), (self.server, page)):
            for way in ("OPTIONS", "GET"):
                status, _, got = self.http(way, "/projects", server=where, Origin=other)
                self.assertEqual((status, got.headers["Access-Control-Allow-Origin"]), (403, None))

    def test_one_key_cannot_ask_without_end(self):
        with patch.object(door, "EACH_MINUTE", 2):
            self.server = self.open()
            self.assertEqual([self.http("GET", "/projects")[0] for _ in range(3)], [200, 200, 429])
            self.assertEqual(self.http("GET", "/projects", key=self.reader)[0], 200)
        limit = door.Limit()
        with contextlib.ExitStack() as turns:
            for _ in range(door.FOR_ONE):
                turns.enter_context(limit.turn("a"))
            with patch.object(door, "PATIENCE", .1), self.assertRaises(door.Refused), limit.turn("a"):
                pass
            turns.enter_context(limit.turn("b"))
        with limit.turn("a"):
            pass

    def test_several_questions_at_once_all_get_an_answer(self):
        real, now, most, lock = door.subprocess.run, [0], [0], threading.Lock()

        def run(*a, **k):
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            time.sleep(.1)
            try:
                return real(*a, **k)
            finally:
                with lock:
                    now[0] -= 1

        with patch.object(door.subprocess, "run", run), concurrent.futures.ThreadPoolExecutor(12) as pool:
            self.assertEqual(list(pool.map(lambda _: self.http("GET", "/projects")[0], range(12))), [200] * 12)
        self.assertEqual(most, [door.FOR_ONE])

    def test_guessing_starts_no_work_and_shuts_nobody_out(self):
        """Also right after the start, and with a request that the factory could not even read."""
        for n in range(3 * door.EACH_MINUTE):
            self.assertEqual(self.http("POST", "/ask", b'{"query":"\\ud800"}', key=f"outside:{n:064x}")[0], 401)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.http("GET", "/projects", key=self.reader)[0], 200)
        self.offset += 10
        ends = self.key("short", expires=core.now() + 5)
        self.offset += 10
        before = len(self.asked)
        self.assertEqual((self.http("GET", "/projects", key=ends)[0], len(self.asked)), (401, before))
        off = self.key("off")
        with self.factory() as c:
            g = next(g for g in c.all("access") if g.get("outside") == "off")
        self.owner("access.revoke", id=g["id"], expected=g["rev"])
        self.assertEqual((self.http("GET", "/projects", key=off)[0], len(self.asked)), (401, before))
        self.server.factory.home = self.folder
        self.assertEqual(self.http("GET", "/projects")[0], 503)

    def test_a_slow_caller_loses_its_place(self):
        with patch.object(door, "AT_MOST", 1), patch.object(door, "AT_ONCE", 2):
            server = self.open()
            slow = [self.raw(b"GET /projects HTTP/1.1\r\n", server, read=False) for _ in range(2)]
            time.sleep(.2)
            with self.assertRaises((http.client.HTTPException, OSError)):
                self.http("GET", "/projects", server=server)
            end = time.monotonic() + 8
            while time.monotonic() < end and server.callers:
                for link in slow:
                    with contextlib.suppress(OSError):
                        link.sendall(b"X")
                time.sleep(.1)
            self.assertEqual(self.http("GET", "/projects", server=server)[0], 200)

    def test_one_caller_cannot_take_every_place(self):
        calls = [(door.caller(text), want) for text, want in (("127.0.0.1", None), ("::1", None), ("::ffff:127.0.0.1", None), ("::ffff:192.0.2.1", "192.0.2.1"),
                                                             ("192.0.2.1", "192.0.2.1"), ("2001:db8::1", "2001:db8::/64"), ("fe80::1%en0", "fe80::/64"))]
        self.assertEqual([who and str(who) for who, _ in calls], [want for _, want in calls])
        server = self.open()
        self.assertEqual([server._enter(("192.0.2.1", 1)) for _ in range(door.FROM_ONE + 1)], [True] * door.FROM_ONE + [False])
        self.assertTrue(server._enter(("192.0.2.2", 1)))
        self.assertTrue(all(server._enter(("127.0.0.1", 1)) for _ in range(door.AT_ONCE - door.FROM_ONE - 1)))
        self.assertFalse(server._enter(("127.0.0.1", 1)))
        server._leave(("192.0.2.1", 1))
        self.assertTrue(server._enter(("192.0.2.1", 1)))

    def test_it_speaks_https_with_a_certificate(self):
        cert, private = self.folder / "cert.pem", self.folder / "private.pem"
        subprocess.Popen(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2", "-subj", "/CN=127.0.0.1",
                          "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", private, "-out", cert], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait(30)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, private)
        server = self.open(tls=tls)
        self.assertEqual(self.http("GET", "/projects", server=server, context=ssl.create_default_context(cafile=str(cert)))[0], 200)
        with self.assertRaises(ssl.SSLError):
            self.http("GET", "/projects", server=server, context=ssl.create_default_context())


class Program(unittest.TestCase):
    def test_it_goes_on_after_the_version_that_started_it_is_gone(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in ("old", "new"):
            (root / "versions" / name / "bin").mkdir(parents=True)
            (root / "versions" / name / "bin/millwright").touch()
        old = root / "versions/old/bin/millwright"
        self.assertEqual(door.lasting(old), str(old))
        (root / "current").symlink_to("versions/old")
        self.assertEqual(door.lasting(root / "current/bin/millwright"), str(root / "current/bin/millwright"))
        self.assertEqual(door.lasting(old), str(root / "current/bin/millwright"))
        alone = root / "millwright"
        alone.touch()
        self.assertEqual(door.lasting(alone), str(alone))

    def run_(self, *args):
        return subprocess.run([sys.executable, "-IB", str(ROOT / "scripts/door.py"), *args], capture_output=True, text=True, timeout=20)

    def test_it_opens_nothing_to_others_without_a_certificate(self):
        for address in ("0.0.0.0:0", "192.0.2.1:8790", "[::]:0"):
            done = self.run_("--listen", address)
            self.assertEqual((done.returncode, "an address that others can reach" in done.stderr), (2, True), done.stderr)
        self.assertEqual(self.run_("--listen", "example.com:80").returncode, 2)
        self.assertEqual(self.run_("--certificate", "x").returncode, 2)
        self.assertIn("its own key", self.run_("--help").stdout)


del Case
if __name__ == "__main__":
    unittest.main()
