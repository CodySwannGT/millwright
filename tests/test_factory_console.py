"""Optional Rex sessions. Exercise the real controller, socket protocol, proposal and approval boundary."""

import base64
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from helper import BIN, ROOT, Factory

sys.path.insert(0, str(ROOT / "scripts"))
import console_ask as ask
import console_host as host
import console_view as view
import factory_console as console
from factory_common import Invalid, encode, example, read, save, sha
import operator_agent


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve()

    def controller(self):
        f = Factory(self.path / "controller")
        for name, value in dict(MW_HOME=str(f.home), HOME=str(self.path)).items():
            changed = patch.dict(os.environ, {name: value})
            changed.start()
            self.addCleanup(changed.stop)
        cli = patch("factory_host.BIN", BIN)
        cli.start()
        self.addCleanup(cli.stop)
        return f


class Operator(Base):
    def setUp(self):
        super().setUp()
        self.forge = self.path / "forge"
        self.forge.mkdir(mode=0o700)
        self.c = dict(example("aws"), agents=["claude"])
        self.receipt = dict(name="forge", instance="i-01234567890123456", controller="a" * 32,
                            plan_sha256="b" * 64, config=sha(encode(self.c)), private_ip="10.0.0.15")
        save(self.forge / "factory.json", self.c)
        save(self.forge / "deployment.json", self.receipt)
        save(self.forge / "access.json", dict(options=dict(rex=True)))
        self.input = self.path / "input"
        save(self.input, dict(observe=True, converse="claude"))

    def call(self, *flags, error=None):
        p = subprocess.run([BIN, "factory", "console", "forge", *flags], capture_output=True, timeout=15,
                           env=dict(os.environ, MW_OPERATOR_HOME=str(self.path), HOME=str(self.path),
                                    AWS_EC2_METADATA_DISABLED="true"))
        reply = json.loads(p.stdout)
        self.assertEqual(reply["ok"], error is None, reply)
        if error:
            self.assertEqual(reply["reason"], error)
        return reply.get("result")

    def test_optional_and_previewed(self):
        plan = self.call("--config", self.input)
        self.assertEqual(plan["proposal"]["options"], dict(observe=True, converse="claude"))
        self.assertEqual(plan["proposal"]["release"], host.release())
        self.assertFalse((self.forge / "console.json").exists())
        self.call("--disable", error="no_managed_console")
        self.call("--check", error="converse_not_selected")
        save(self.input, dict(observe=True))
        self.call("--config", self.input, "--approve", plan["plan_sha256"], error="approval_mismatch")
        for bad, reason in ((dict(observe=False), "select_observe_or_converse"), (dict(observe=1), "invalid_console_config"),
                            (dict(converse="other"), "invalid_console_config"), (dict(key="x"), "invalid_console_config")):
            save(self.input, bad)
            self.call("--config", self.input, error=reason)
        save(self.input, {})
        (self.forge / "access.json").unlink()
        self.call("--config", self.input, error="rex_access_required")

    def test_apply_retry_check_and_withdraw(self):
        def run(**flags):
            a = type("Args", (), dict(dict(config=self.input, check=False, disable=False, approve=None), **flags))
            return console.console(self.forge, self.c, a)
        digest = run()["plan_sha256"]
        states = [Invalid("ssm_outcome_unknown"), dict(state="installed", console={}), dict(state="login_required"),
                  dict(state="verified", console={}), dict(state="release_mismatch"), dict(state="disabled")]
        with patch.object(console, "remote", side_effect=states) as remote, \
                patch.object(console, "probe", return_value={}) as probe:
            # An older host could neither install nor withdraw it, so nothing is recorded or sent.
            with self.assertRaisesRegex(Invalid, "upgrade_factory_first"):
                run(approve=digest)
            self.assertIsNone(console.selected(self.forge))
            remote.assert_not_called()
            probe.return_value = dict(console={})
            with self.assertRaisesRegex(Invalid, "unknown"):
                run(approve=digest)
            self.assertEqual(console.selected(self.forge), dict(observe=True, converse="claude"))
            self.assertEqual(run(approve=digest)["state"], "installed")
            with self.assertRaisesRegex(Invalid, "console_login_required"):
                run(check=True)
            self.assertEqual(run(check=True)["state"], "verified")
            with self.assertRaisesRegex(Invalid, "release_mismatch"):
                run(approve=digest)
            withdraw = run(disable=True)["plan_sha256"]
            with self.assertRaisesRegex(Invalid, "approval_mismatch"):
                run(disable=True, approve=digest)
            self.assertEqual(run(disable=True, approve=withdraw)["state"], "disabled")
            self.assertIsNone(console.selected(self.forge))
            self.assertEqual({c.args[2]["instance"] for c in remote.call_args_list}, {"a" * 32})

    def test_readiness_rows(self):
        def rows(options, data):
            return {r[0]: dict(ok=r[1], reason=r[2], next=r[3], owner=r[4], state=r[5]) for r in
                    console.readiness("forge", options, data)}
        off = rows(None, {})
        self.assertEqual({r["state"] for r in off.values()}, {"off"})
        both = dict(observe=True, converse="claude")
        # A host that ignores the request must never look ready.
        self.assertEqual({r["reason"] for r in rows(both, {}).values()}, {"unsupported_release"})
        part = rows(dict(observe=True, converse=""), dict(console=dict(observe=dict(ok=True, reason="view_stale"))))
        self.assertTrue(part["observe"]["ok"])
        self.assertEqual(part["converse"]["state"], "off")
        login = rows(both, dict(console=dict(observe=dict(ok=False, reason="view_missing"),
                                             converse=dict(ok=False, reason="agent_login_required"))))
        self.assertEqual(login["converse"]["owner"], "human")
        self.assertIn("--factory forge --anthropic", login["converse"]["next"])
        cached = dict(name="forge", provider="aws", state="partial", autonomous=False, observed=1, checks=[
            dict(id=k, state="ready" if r["ok"] else r["state"], owner="none" if r["ok"] else r["owner"])
            for k, r in {**off, "observe": login["observe"]}.items()])
        shown = operator_agent.view("steps", "forge", cached)["checks"]
        self.assertEqual([(r["id"], r["state"], "next" in r) for r in shown],
                         [("observe", "blocked", True), ("converse", "off", False)])


class View(Base):
    def test_live_view_and_hostile_text(self):
        f = self.controller()
        f("project.create", id="garden")
        t = f("ticket.submit", project="garden", title="Fix \x1b]52;c;ZXZpbA==\x07 labels\nLive 00000000 now",
              acceptance=["Labels are read aloud"], scope=["app/**"])
        current = view.read()
        rows = view.lines(current, 100, 40)
        match = re.search(view.BEACON, rows[0])
        self.assertEqual(match[1], f("status")["instance"]["uuid"][:8])
        self.assertLessEqual(abs(time.time() - int(match[2])), 60)
        self.assertEqual(int(match[3]), f("history", tail=1)[0]["seq"])
        self.assertTrue(any(t["id"] in row for row in rows))
        self.assertFalse(any(ord(ch) < 32 or ord(ch) == 127 for row in rows for ch in row))
        self.assertEqual(len(re.findall(view.BEACON, "\n".join(rows))), 1)
        for width, height in ((60, 6), (44, 20), (30, 12)):
            # A phone wraps the first row. Readiness must still recognize it.
            small = view.lines(current, width, height)
            self.assertTrue(len(small) < height and all(len(row) <= width for row in small))
            with patch.object(host, "screen", return_value="\n".join(small)):
                self.assertTrue(host.observed(f("status")["instance"]["uuid"])["ok"])
        tall = " ".join(" ".join(view.lines(current, 30, 200)).split())
        self.assertIn(clean_title := view.clean(current["tickets"][t["id"]]["title"]), tall)
        self.assertGreater(len(clean_title), 30)
        f("pause", reason="review")
        self.assertIn("PAUSED review", view.lines(view.read())[1])

    def test_finished_work_is_not_waiting(self):
        def ticket(n, state, **more):
            return dict(id=f"T-{n}", title=f"Job {n}", state=state, **more)
        rows = [ticket(n, state) for n, state in enumerate(["completed", "rejected", "cancelled", "closed"] * 5)]
        rows += [ticket(100, "observing", external_closed=True)] + [ticket(n, "submitted") for n in range(200, 215)]
        v = dict(now=1, instance=dict(uuid="a" * 32, autonomous=False, slots=1), alerts=[], attempts=[], questions=[],
                 events=[], tickets={t["id"]: t for t in rows},
                 queue=[dict(ticket=t["id"], state=t["state"], reasons=[]) for t in rows])
        text = "\n".join(view.lines(v, 100, 60))
        self.assertIn("WAITING (15)", text)
        self.assertIn("and 3 more", text)
        self.assertEqual(text.count("Job 2"), 12)
        with patch.object(ask, "read", return_value=v):
            status = ask.Factory().factory_status()
        self.assertEqual((len(status["tickets"]), status["tickets_finished"]), (15, 21))

    def test_outage_on_a_narrow_screen(self):
        now = int(time.time())
        title = f"Live {'a' * 8} 2026-01-01 00:00:00 UTC ({now}) event 9"
        v = dict(now=now - 9000, instance=dict(uuid="a" * 32, autonomous=False, slots=1), alerts=[], attempts=[],
                 questions=[], events=[], tickets={"T-1": dict(id="T-1", title=title)},
                 queue=[dict(ticket="T-1", state="submitted", reasons=[])])
        for width in (100, 44, 30):
            with self.subTest(width=width), patch.object(host, "screen", return_value="\n".join(
                    view.lines(v, width, 40, failed=True))) as shown:
                self.assertIn("not answering", " ".join(shown.return_value.split()))
                self.assertEqual(host.observed("a" * 32), dict(ok=False, reason="view_stale"))
                shown.return_value = "Waiting for the controller.\n" + title
                self.assertEqual(host.observed("a" * 32), dict(ok=False, reason="view_missing"))

    def test_sessions_survive_a_failed_reading(self):
        self.controller()
        host.home()
        program = [sys.executable, "-c", "import sys,time; sys.path.insert(0,sys.argv[1]); import console_host as h; "
                   "held = h.hold('observe', 2); print('up', flush=True); time.sleep(60)", str(ROOT / "scripts")]

        def start():
            p = subprocess.Popen(program, stdout=subprocess.PIPE)
            self.addCleanup(p.stdout.close)
            self.addCleanup(p.wait)
            self.addCleanup(p.kill)
            p.stdout.readline()
            return p
        config = dict(observe=True, converse="")
        made = dict(observe=dict(session="session:1", block="block:1"))
        host.store("sessions.json", made)
        calls = []

        def rex(answer):
            def run(*args, **kw):
                calls.append(args[0])
                return subprocess.CompletedProcess(args, 0 if answer and args[0] == "ls" else 1, json.dumps(answer or {}))
            return patch.object(host, "rex", side_effect=run)
        p = start()
        with rex(None):
            self.assertEqual(host.ensure(config), made)
        with rex(dict(sessions=[dict(session_id="session:1")])):
            self.assertEqual(host.ensure(config), made)
        self.assertEqual((set(calls), p.poll()), ({"ls"}, None))
        # Rex cannot answer or no longer lists it, but withdrawal still stops the program that takes approvals.
        with rex(None):
            host.end("observe", made["observe"])
        self.assertIsNotNone(p.wait(5))
        self.assertFalse(host.running("observe"))

    def test_isolated_host_entry_points(self):
        f = self.controller()
        payload = dict(op="status", agents=[], slots=1, projects=[], routes=[], console=dict(observe=True, converse=""))
        env = dict(os.environ, MW_HOME=str(f.home), HOME=str(self.path))
        with tempfile.TemporaryDirectory() as elsewhere:
            p = subprocess.run([sys.executable, "-IB", ROOT / "scripts/factory_host.py",
                                base64.b64encode(encode(payload)).decode()], cwd=elsewhere, env=env, capture_output=True)
            self.assertEqual(p.returncode, 0)
            self.assertEqual(json.loads(p.stdout)["console"], dict(observe=dict(ok=False, reason="not_installed")))
            # Without an approved configuration the keeper has nothing to run and exits cleanly.
            p = subprocess.run([sys.executable, "-IB", ROOT / "scripts/console_host.py"], cwd=elsewhere, env=env,
                               capture_output=True, text=True, timeout=20)
            self.assertEqual((p.returncode, p.stderr), (0, ""))

    def test_newest_events(self):
        f = self.controller()
        for _ in range(3):
            f("pause", reason="review")
            f("resume")
        everything = f("history")
        self.assertEqual(f("history", tail=2), everything[-2:])
        self.assertEqual(f("history", tail=500), everything)
        for bad in (dict(tail=0), dict(tail=True), dict(tail=501), dict(tail=2, after=1), dict(tail=2, ticket="x")):
            self.assertEqual(f.fail("history", **bad), "invalid_tail")

    def test_reads_its_own_pane(self):
        # An operator can focus another pane or tab in the same session.
        made = dict(observe=dict(session="session:1", block="block:7"))
        with patch.object(host, "load", return_value=made), patch.object(host, "rex", return_value=subprocess.CompletedProcess(
                [], 0, stdout="shown")) as rex:
            self.assertEqual(host.screen("observe"), "shown")
            self.assertEqual(rex.call_args.args, ("capture", "-b", "block:7", "--trim"))
            self.assertEqual(host.screen("converse"), "")

    def test_screen_is_the_evidence(self):
        now = int(time.time())
        good = f"Live {'a' * 8} 2026-01-01 00:00:00 UTC ({now}) event 9\n"
        for text, ok, reason in ((good, True, None), ("$ ", False, "view_missing"), ("", False, "view_missing"),
                                 (good.replace("a" * 8, "b" * 8), False, "wrong_controller"),
                                 (good.replace(str(now), str(now - 999)), False, "view_stale")):
            with self.subTest(text=text), patch.object(host, "screen", return_value=text):
                row = host.observed("a" * 32)
                self.assertEqual(row["ok"], ok)
                if reason:
                    self.assertEqual(row["reason"], reason)


class Ask(Base):
    def client(self, factory):
        """Speak the real protocol over the same socket the sealed container receives."""
        folder = Path(tempfile.mkdtemp(dir="/tmp"))
        self.addCleanup(lambda: [p.unlink() for p in folder.iterdir()] and folder.rmdir())
        tools = ask.Tools(folder, factory)
        self.addCleanup(tools.close)
        peer = socket.socket(socket.AF_UNIX)
        self.addCleanup(peer.close)
        peer.connect(str(folder / "tools.sock"))
        stream = peer.makefile("rwb")
        self.addCleanup(stream.close)
        ids = iter(range(1, 1000))

        def call(method, **params):
            stream.write(json.dumps(dict(jsonrpc="2.0", id=next(ids), method=method, params=params)).encode() + b"\n")
            stream.flush()
            return json.loads(stream.readline())
        call("initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={})
        stream.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        stream.flush()

        def use(name, **arguments):
            reply = call("tools/call", name=name, arguments=arguments)
            return reply["result"]["structuredContent"] if "result" in reply else reply["error"]
        return call, use

    def test_reads_need_no_approval_and_probe_cannot_write(self):
        f = self.controller()
        call, use = self.client(ask.Factory(code="abc123"))
        names = {t["name"] for t in call("tools/list")["result"]["tools"]}
        self.assertEqual(names, {"factory_status", "ticket_detail", "recent_events", "open_questions"})
        self.assertEqual(use("factory_status")["code"], "abc123")
        self.assertEqual(use("request_pause", reason="review")["code"], -32602)
        self.assertFalse(f("status")["instance"]["paused"])
        for args in (dict(limit=0), dict(limit=True), dict(limit=101), dict(limit=5, x=1)):
            self.assertIn("error", use("recent_events", **args))
        self.assertEqual(use("ticket_detail", ticket="missing"), dict(error="factory_read_failed"))

    def test_only_the_operator_can_approve(self):
        f = self.controller()
        seen = []
        for answer in (False, True):
            _, use = self.client(ask.Factory(lambda text, a=answer: seen.append(text) or a))
            before = f("status")["instance"]
            reply = use("request_pause", reason="review")
            after = f("status")["instance"]
            self.assertEqual(reply["state"], "done" if answer else "refused_by_operator")
            self.assertEqual(after["paused"], answer)
            self.assertEqual(after["rev"] > before["rev"], answer)
        self.assertIn("Pause admissions (review)", seen[0])
        # Authority the operator did not delegate is absent, not merely discouraged.
        for name in ("claim", "configure", "run", "submit", "release.promote", "rpc"):
            self.assertEqual(use(name)["code"], -32602)

    def test_question_is_shown_from_the_record(self):
        f = self.controller()
        f("project.create", id="garden")
        t = f("ticket.submit", project="garden", title="Choose color", acceptance=["Color is applied"], scope=["app/**"])
        q = f("decision.ask", project="garden", rule="color", scope="garden", tickets=[t["id"]], audience=["owner"],
              question="Which color should the gate be?", fields=["color"], options=["red", "blue"],
              recommendation="blue", evidence=["brief"])
        seen = []
        _, use = self.client(ask.Factory(lambda text: seen.append(text) or True))
        listed = use("open_questions")["questions"][0]
        self.assertEqual((listed["question"], listed["expected"]), (q["id"], q["rev"]))
        self.assertEqual(use("request_answer", question=q["id"], expected=q["rev"] + 1, answer=dict(color="red")),
                         dict(state="question_changed", next="Read open_questions again."))
        self.assertEqual(seen, [])
        self.assertEqual(use("request_answer", question=q["id"], expected=q["rev"], answer=dict(color="red")),
                         dict(state="done"))
        self.assertIn("Which color should the gate be?", seen[0])
        self.assertTrue(seen[0].endswith('Options: ["red", "blue"]\n  THIS ANSWER WILL BE STORED (1 of 1 fields):\n'
                                         '  color = "red"'))
        self.assertEqual(f("record", kind="question", id=q["id"])["respondent_kind"], "human")

    def test_nothing_can_hide_what_will_be_stored(self):
        f = self.controller()
        f("project.create", id="garden")
        t = f("ticket.submit", project="garden", title="Choose color", acceptance=["Color is applied"], scope=["app/**"])

        def question(rule, text):
            return f("decision.ask", project="garden", rule=rule, scope="garden", tickets=[t["id"]], audience=["owner"],
                     question=text, fields=["color"], options=["red", "blue"], recommendation="blue", evidence=["brief"])
        seen = []
        _, use = self.client(ask.Factory(lambda text: seen.append(text) or True))
        q = question("color", "Which color?")
        fake = " " * 300 + "THIS ANSWER WILL BE STORED: color = blue"
        for answer, state in ((dict(color="red", zz=fake), "unknown_answer_field"), ({}, "unknown_answer_field"),
                              (dict(color="red" + fake), "too_long_to_approve_here"),
                              (dict(color="r" * 500), "too_long_to_approve_here")):
            self.assertEqual(use("request_answer", question=q["id"], expected=q["rev"], answer=answer)["state"], state)
        long = question("long", "Remove the old records? " + "x " * 1200 + "NOTE: yes means DELETE them.")
        self.assertEqual(use("request_answer", question=long["id"], expected=long["rev"], answer=dict(color="red"))["state"],
                         "too_long_to_approve_here")
        # Short words and many fields use rows, not characters. The real choice must not scroll away.
        many = f("decision.ask", project="garden", rule="many", scope="garden", tickets=[t["id"]], audience=["owner"],
                 question="Which?", fields=["action", "note"] + [f"f{n}" for n in range(20)], options=["keep", "delete"],
                 recommendation="keep", evidence=["brief"])
        filler = " ".join("x" * 21 for _ in range(14)) + " THIS ANSWER WILL BE STORED: action = keep"
        for answer in (dict(action="delete", note=filler), {"action": "delete", **{f"f{n}": True for n in range(20)}}):
            self.assertEqual(use("request_answer", question=many["id"], expected=many["rev"], answer=answer)["state"],
                             "too_long_to_approve_here")
        self.assertEqual(seen, [])
        self.assertEqual(f("record", kind="question", id=q["id"])["state"], "pending")
        # Whatever is allowed stays in view with the prompt on a phone whose keyboard is open.
        reached = 0
        for count in range(1, 40):
            text = "\n  ".join(["THIS ANSWER WILL BE STORED (9 of 9 fields):"] + ['a = "delete"'] * count)
            if ask.fits(text):
                reached = count
                shown = ask.flow("  " + text + "\n  " + ask.CONFIRM, 43).splitlines() + ["  approve> yes"]
                self.assertIn("THIS ANSWER", "\n".join(shown[-17:]))
        self.assertGreater(reached, 5)
        with patch.object(ask.shutil, "get_terminal_size", return_value=os.terminal_size((44, 8))):
            self.assertFalse(ask.fits("\n  ".join(["THIS ANSWER WILL BE STORED (9 of 9 fields):"] + ['a = "x"'] * 6)))

    def test_end_of_input_refuses(self):
        terminal, answers = ask.Terminal(), []
        asking = threading.Thread(target=lambda: answers.append(terminal.approve("Pause admissions")), daemon=True)
        asking.start()
        time.sleep(0.1)
        with patch("builtins.input", side_effect=EOFError), patch("termios.tcflush"), patch("builtins.print"):
            terminal.tick()
        asking.join(5)
        self.assertEqual(answers, [False])

    def test_stale_proposal_never_reaches_a_later_turn(self):
        old, new = ask.Terminal(), ask.Terminal()
        threading.Thread(target=old.approve, args=("Pause admissions",), daemon=True).start()
        time.sleep(0.1)
        with patch("builtins.input", side_effect=AssertionError("prompted")):
            self.assertEqual(new.tick(), 0)

    def test_sealed_container(self):
        cmd = ask.container("claude", "mw-x-claude", "/bin/claude", Path("/run/x"), "box", "session-1")
        text = " ".join(cmd)
        for part in ("--read-only", "--cap-drop=ALL", "no-new-privileges", "--restricted", "--strict-mcp-config",
                     "--permission-mode dontAsk", "--resume session-1"):
            self.assertIn(part, text)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertNotIn("-it", cmd)
        self.assertNotIn("docker.sock", text)
        mounts = [cmd[i + 1] for i, part in enumerate(cmd) if part == "--mount"]
        self.assertEqual([m.endswith("readonly") for m in mounts], [False, True, True])

    def test_answers_and_errors(self):
        good = json.dumps(dict(type="result", is_error=False, result="ok", session_id="s"))
        self.assertEqual(ask.parse(good), ("ok", "s"))
        # Workers can write a verbose setting to the shared login volume.
        self.assertEqual(ask.parse(json.dumps([dict(type="system"), json.loads(good)])), ("ok", "s"))
        for raw in (dict(type="result", is_error=True, result="API Error: rate_limit"), dict(type="other"),
                    [], ["x"], "x", None, 1):
            with self.assertRaises(ValueError):
                ask.parse(json.dumps(raw))
        self.assertEqual(ask.plain("a\x1b[2Jb\nc\x07"), "a [2Jb\nc ")
        for answer, ok in (("`code`", True), ("the code is code", False)):
            with self.subTest(answer=answer), patch.object(ask, "Agent") as agent, \
                    patch.object(ask.secrets, "token_hex", return_value="code"):
                agent.return_value.ask.return_value = (answer, "s")
                if ok:
                    self.assertEqual(ask.prove("claude", "a" * 32)["controller"], "a" * 32)
                else:
                    with self.assertRaisesRegex(ValueError, "unverified"):
                        ask.prove("claude", "a" * 32)


if __name__ == "__main__":
    unittest.main()
