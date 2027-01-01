"""Agents outside the factory ask and open tickets with the key of their place, whatever program they use."""
import contextlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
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
import ops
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
        key = self.key()
        answer = self.says(key, ASK, query="refund")
        self.assertEqual(answer, self.owner("ontology.ask", project="shop", query="refund"))
        self.assertIn("Money back to a customer of shop", json.dumps(answer))
        self.assertEqual(self.says(key, LIST), dict(projects=[dict(project="shop", repositories=["shop"])], may_open_tickets=True))

    def test_a_key_reaches_only_its_own_projects(self):
        one, both = self.key(), self.key("editor", ("shop", "crm"), "read")
        for op, a in ((ASK, dict(query="refund")), (SHOW, {}), (OPEN, dict(title="A", text="B"))):
            # A project of somebody else looks like one that does not exist.
            self.assertEqual([self.says(one, op, project=p, **a) for p in ("crm", "nothing")], ["unknown_project"] * 2)
        self.assertEqual(self.says(both, ASK, query="refund"), "choose_project")
        self.assertIn("customer of crm", json.dumps(self.says(both, ASK, project="crm", query="refund")))
        self.assertNotIn("crm", json.dumps(self.says(one, ASK, query="refund crm")))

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

    def test_the_rights_change_without_a_new_key_and_a_new_key_ends_the_old_one(self):
        key = self.key()
        now = self.owner("outside.list")[0]
        a = dict(id="chat", projects=["crm"], may="read", expected=now["revision"])
        self.assertEqual(controller.invoke(dict(schema=1, op="outside.allow", args=dict(a, approve="0" * 64)))["reason"], "approval_changed")
        plan = self.owner("outside.allow", **a)
        self.assertFalse(plan["new_key"])
        self.assertEqual(self.says(key, LIST)["projects"][0]["project"], "shop")
        self.owner("outside.allow", **a, approve=plan["approve"])
        self.assertEqual(self.says(key, LIST), dict(projects=[dict(project="crm", repositories=["crm"])], may_open_tickets=False))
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
        for wrong in (dict(projects=[]), dict(projects="shop"), dict(projects=["nothing"]), dict(may="everything"), dict(expires=1), dict(expires="soon"),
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
        self.assertNotEqual(self.says(key, OPEN, **a)["ticket"], first["ticket"])

    def test_a_key_cannot_slip_anything_into_a_ticket(self):
        key = self.key()
        for more in (dict(authorized=True), dict(budget=dict(cash=5)), dict(risk="routine"), dict(profile="writer"), dict(scope=["shop/"]), dict(source="local")):
            self.assertEqual(self.says(key, OPEN, title="A", text="B", **more), "invalid_ticket")
        for bad in (dict(title=""), dict(title=" "), dict(title="a" * 201), dict(text="a" * 20001), dict(title=3), dict(text=None)):
            self.assertEqual(self.says(key, OPEN, **dict(dict(title="A", text="B"), **bad)), "invalid_ticket")
        for link in ("http://chat.example/1", "https://me:word@chat.example/", "javascript:alert(1)", "https://chat.example/ x", 5, "https://chat.example/?password=" + SECRET):
            self.assertEqual(self.says(key, OPEN, title="A", text="B", link=link), "invalid_link", link)

    def test_a_password_stays_out_of_the_ticket(self):
        key = self.key()
        made = self.says(key, OPEN, title="Change the login", text=f"It is now password: {SECRET} and has to change.")
        self.assertIn("left_out", made)
        with self.factory() as c:
            self.assertNotIn(SECRET, json.dumps([dict(r) for r in c.all("ticket")]))
            self.assertIn("[left out]", c.need("ticket", made["ticket"])["instructions"])
            self.assertNotIn(SECRET, " ".join(str(tuple(row)) for t in ("records", "events", "requests") for row in c.db.execute("select * from " + t)))
        self.assertEqual(self.says(key, OPEN, title="A", text="-----BEGIN " + "PRIVATE KEY-----"), "notice_holds_credential")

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
            c.call("ticket.submit", dict(project="crm", title="Of another client"))
            t = c.call("ticket.submit", dict(project="shop", title="The password: " + SECRET))
        every = self.says(key, SHOW, state="all")
        self.assertEqual({t["title"]: (t["state"], t["waits_for_a_person"]) for t in every["tickets"] if t["title"].startswith("Ticket")}, {
            "Ticket 0": ("waiting", False), "Ticket 1": ("being worked on", False), "Ticket 2": ("being checked", False), "Ticket 3": ("done", False),
            "Ticket 4": ("closed", False), "Ticket 5": ("stopped", True)})
        self.assertEqual(len(self.says(key, SHOW)["tickets"]), 5)
        for hidden in ("Only for us inside", "another client", SECRET, "budget", "profile"):
            self.assertNotIn(hidden, json.dumps(every))
        with patch.object(outside, "PAGE", 3):
            first = self.says(key, SHOW, state="all")
            self.assertEqual((len(first["tickets"]), first["next"]), (3, 3))
            self.assertEqual(len({t["ticket"] for n in (0, 3, 6) for t in self.says(key, SHOW, state="all", offset=n)["tickets"]}), 7)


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
        server = door.Door(("127.0.0.1", 0), door.Factory("unused"), release="1.2.3", **more)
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
        want = self.owner("ontology.ask", project="shop", query="refund")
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
        self.assertEqual(self.http("POST", "/ask", b"x" * (door.LARGEST + 1))[0], 400)
        self.assertEqual(self.http("POST", "/ask", dict(query="refund"), Transfer_Encoding="chunked")[0], 400)
        self.assertEqual([self.http(m, p)[0] for m, p in (("GET", "/mcp"), ("DELETE", "/mcp"), ("GET", "/ask"), ("GET", "/"), ("GET", "/../state.db"))], [405, 405, 405, 404, 404])
        self.assertEqual(self.http("GET", "/projects", Origin="https://elsewhere.example")[0], 403)
        self.assertEqual(self.http("GET", "/projects", server=self.open(origins=["https://plan.example"]), Origin="https://plan.example")[0], 200)

    def test_too_many_questions_wait_a_minute(self):
        with patch.object(door, "EACH_MINUTE", 2), patch.object(door, "UNKNOWN_EACH_MINUTE", 2):
            self.server = self.open()
            self.assertEqual([self.http("GET", "/projects")[0] for _ in range(4)], [200, 200, 200, 429])
            self.assertEqual(self.http("GET", "/projects", key=self.reader)[0], 200)
            before = len(self.asked)
            self.assertEqual([self.http("GET", "/projects", key="outside:" + str(n) * 64)[0] for n in range(4)], [401, 401, 429, 429])
            # Guessing reaches the factory no more, and a key that is known still does.
            self.assertEqual((len(self.asked) - before, self.http("GET", "/projects", key=self.reader)[0]), (2, 200))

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
    def run_(self, *args):
        return subprocess.run([sys.executable, "-IB", str(ROOT / "scripts/door.py"), *args], capture_output=True, text=True, timeout=20)

    def test_it_opens_nothing_to_others_without_a_certificate(self):
        for address in ("0.0.0.0:0", "192.0.2.1:8790", "[::]:0"):
            done = self.run_("--listen", address)
            self.assertEqual((done.returncode, "--certificate" in done.stderr), (2, True), done.stderr)
        self.assertEqual(self.run_("--listen", "example.com:80").returncode, 2)
        self.assertEqual(self.run_("--certificate", "x").returncode, 2)
        self.assertIn("its own key", self.run_("--help").stdout)


del Case
if __name__ == "__main__":
    unittest.main()
