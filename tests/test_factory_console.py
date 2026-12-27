"""Optional Rex sessions. Exercise the real controller, socket protocol, proposal and approval boundary."""

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import select
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from helper import BIN, ROOT, Factory

sys.path.insert(0, str(ROOT / "scripts"))
import console_agent as agent_session
import console_ask as ask
import console_host as host
import console_update
import console_view as view
import factory_console as console
import factory_control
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
        for bad, reason in ((dict(observe=False), "select_a_session"), (dict(codex_session=True), "agent_not_selected"),
                            (dict(claude_session="yes"), "invalid_console_config"), (dict(observe=1), "invalid_console_config"),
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
            probe.return_value = dict(console=dict(observe={}, converse={}))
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

    def test_template_sets_up_every_session(self):
        p = subprocess.run([BIN, "factory", "example", "console"], capture_output=True, check=True, timeout=15)
        template = json.loads(p.stdout)["result"]
        self.assertEqual(console.settings(template, ["claude", "codex"]), template)
        self.assertEqual({key for key, value in template.items() if value}, set(host.SESSIONS))

    def test_direct_sessions_across_releases(self):
        chosen = console.settings(dict(observe=False, codex_session=True, claude_session=True), ["claude", "codex"])
        self.assertEqual(chosen, dict(observe=False, converse="", claude_session=True, codex_session=True))
        # An unselected session leaves the record and digest from 1.37 unchanged.
        self.assertEqual(console.settings(dict(claude_session=False), []), dict(observe=True, converse=""))
        sent = []
        reply = dict(instance="a" * 32)
        with patch.object(factory_control, "remote", side_effect=lambda c, r, payload: sent.append(payload) or reply):
            for options, base, direct in ((dict(observe=True, converse=""), dict(observe=True, converse=""), []),
                                          (chosen, None, ["claude_session", "codex_session"]),
                                          (dict(chosen, observe=True), dict(observe=True, converse=""),
                                           ["claude_session", "codex_session"])):
                factory_control.probe(self.c, self.receipt, options)
                self.assertEqual((sent[-1].get("console"), sent[-1]["direct_sessions"]), (base, direct))
        # A 1.37 host answers for the parts it knows. That must not record or send a session it cannot run.
        save(self.input, dict(claude_session=True))
        a = type("Args", (), dict(config=self.input, check=False, disable=False, approve=None))
        plan = console.console(self.forge, self.c, a)
        self.assertIn("administrator access", " ".join(plan["proposal"]["effect"]))
        a.approve = plan["plan_sha256"]
        with patch.object(console, "remote") as remote, \
                patch.object(console, "probe", return_value=dict(console=dict(observe=dict(ok=True)))):
            with self.assertRaisesRegex(Invalid, "upgrade_factory_first"):
                console.console(self.forge, self.c, a)
            remote.assert_not_called()
        self.assertIsNone(console.selected(self.forge))
        # A 1.37 host also reports a withdrawal it only partly made. Keep the record until a newer host confirms it.
        save(self.forge / "console.json", host.split(dict(observe=True, converse="", claude_session=True)))
        a = type("Args", (), dict(config=None, check=False, disable=True, approve=None))
        a.approve = console.console(self.forge, self.c, a)["plan_sha256"]
        with patch.object(console, "remote", return_value=dict(state="disabled", rex=True)) as remote:
            with self.assertRaisesRegex(Invalid, "upgrade_factory_first"):
                console.console(self.forge, self.c, a)
            self.assertTrue(console.selected(self.forge))
            remote.return_value["ended"] = ["claude_session"]
            console.console(self.forge, self.c, a)
        self.assertIsNone(console.selected(self.forge))
        rows = {r[0]: r for r in console.readiness("forge", dict(observe=True, converse="", claude_session=True), dict(
            console=dict(observe=dict(ok=True, reason="observed"),
                         claude_session=dict(ok=False, reason="claude_session_sign_in"))))}
        self.assertEqual((rows["claude_session"][4:6], rows["codex_session"][5]), (("human", "partial"), "off"))
        self.assertIn("session named claude", rows["claude_session"][3])

    def test_readiness_rows(self):
        def rows(options, data):
            return {r[0]: dict(ok=r[1], reason=r[2], next=r[3], owner=r[4], state=r[5]) for r in
                    console.readiness("forge", options, data)}
        off = rows(None, {})
        self.assertEqual({r["state"] for r in off.values()}, {"off"})
        both = dict(observe=True, converse="claude")
        # A host that ignores the request must never look ready.
        self.assertEqual([r["reason"] for r in rows(both, {}).values()], ["unsupported_release"] * 2 + ["not_selected"] * 2)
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
                         [("observe", "blocked", True), ("converse", "off", False),
                          ("claude_session", "off", False), ("codex_session", "off", False)])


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
        program = [sys.executable, "-B", "-c", "import sys,time; sys.path.insert(0,sys.argv[1]); import console_host as h; "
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
            # Only this fixture may answer questions about the operator's user services.
            manager = Path(elsewhere) / "systemctl"
            manager.write_text("#!/bin/sh\nprintf 'inactive\\n'\n")
            manager.chmod(0o700)
            env["PATH"] = elsewhere + os.pathsep + env["PATH"]
            p = subprocess.run([sys.executable, "-IB", ROOT / "scripts/factory_host.py",
                                base64.b64encode(encode(payload)).decode()], cwd=elsewhere, env=env, capture_output=True)
            self.assertEqual(p.returncode, 0)
            self.assertEqual(json.loads(p.stdout)["console"], dict(observe=dict(ok=False, reason="not_installed")))
            # Without an approved configuration the keeper has nothing to run and exits cleanly.
            env["PATH"] = elsewhere
            p = subprocess.run([sys.executable, "-IB", ROOT / "scripts/console_host.py"], cwd=elsewhere, env=env,
                               capture_output=True, text=True, timeout=20)
            self.assertEqual((p.returncode, p.stderr), (0, ""))
            # A missing user bus still cannot confirm termination of a managed session.
            manager.write_text("#!/bin/sh\nexit 1\n")
            p = subprocess.run([sys.executable, "-IB", ROOT / "scripts/console_host.py"], cwd=elsewhere, env=env,
                               capture_output=True, text=True, timeout=20)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("session_not_ended", p.stderr)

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


class Direct(Base):
    def setUp(self):
        super().setUp()
        self.uuid = self.controller()("status")["instance"]["uuid"]
        self.tools = self.path / "tools"
        self.tools.mkdir()
        self.log = self.path / "log"
        for name in ("claude", "codex"):
            self.tool(name, f'test -e "$HOME/{name}-in"')
        self.tool("systemctl", 'echo "$@" >> "$HOME/log"; case "$*" in *update.scope*) echo inactive;; '
                               '*show*) cat "$HOME/state" 2>/dev/null || echo inactive;; '
                               '*stop*) echo inactive > "$HOME/state";; esac')
        for changed in (patch.object(host, "PATH", f"{self.tools}:/usr/bin:/bin"),
                        patch.dict(os.environ, PATH=f"{self.tools}:{os.environ['PATH']}")):
            changed.start()
            self.addCleanup(changed.stop)

    def tool(self, name, body):
        path = self.tools / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)

    def open(self, key):
        lock = host.hold(key, 1)
        self.addCleanup(lock.close)
        return lock

    def test_ready_needs_the_session_and_its_own_sign_in(self):
        config = dict(observe=False, converse="", claude_session=True, codex_session=True)
        host.store("console.json", dict(options=dict(observe=False, converse=""), direct=["claude_session", "codex_session"]))
        self.assertEqual(host.installed(), config)
        self.assertEqual(host.options(dict(config, codex_session=False)),
                         dict(observe=False, converse="", claude_session=True))
        host.store("sessions.json", dict(claude_session=dict(session="s:1"), codex_session=dict(session="s:2")))
        self.open("claude_session")
        with patch.object(host, "existing", return_value={"s:1", "s:2"}) as known:
            self.assertEqual(host.direct("claude")["reason"], "claude_session_closed")
            (self.path / "state").write_text("active")
            # A listed session whose program has ended is not a working agent.
            self.assertEqual(host.status(config, "a" * 32), dict(
                claude_session=dict(ok=False, reason="claude_session_sign_in"),
                codex_session=dict(ok=False, reason="codex_session_missing")))
            (self.path / "claude-in").touch()
            self.assertTrue(host.status(config, "a" * 32)["claude_session"]["ok"])
            with patch.dict(host.AGENTS, claude=("sleep", "9")), patch.object(host.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, "active"), subprocess.TimeoutExpired("claude", 1)]):
                self.assertEqual(host.direct("claude")["reason"], "claude_session_unverified")
            known.return_value = None
            self.assertEqual(host.direct("claude")["reason"], "claude_session_missing")
        self.assertEqual(host.status(dict(config, codex_session=False), "a" * 32),
                         dict(claude_session=dict(ok=False, reason="not_installed")))
        for bad in (dict(config, other_session=True), dict(config, claude_session=1), dict(observe=False, converse=""), []):
            with self.assertRaisesRegex(ValueError, "invalid_console"):
                host.options(bad)

    def test_interrupted_programs_release_their_locks_while_errors_are_retained(self):
        errors = []

        def interrupted(key, start, target, function):
            def fail(*args, **kwargs):
                self.assertTrue(host.running(key))
                raise KeyboardInterrupt

            with patch.object(target, function, side_effect=fail):
                try:
                    start()
                except KeyboardInterrupt as error:
                    # Keep the traceback alive. It must not delay the next owner.
                    errors.append(error)
                else:
                    self.fail(key)
            self.assertFalse(host.running(key), key)

        interrupted("keeper", host.keep, host, "load")
        interrupted("converse", ask.main, host, "load")
        with patch.object(view.sys, "stdout"):
            interrupted("observe", view.main, view, "read")
        interrupted("claude_session", lambda: agent_session.main("claude"), agent_session, "allowed")
        self.assertEqual(len(errors), 4)

    def test_busy_console_cannot_displace_the_recorded_owner(self):
        record = host.home() / "keeper.lock"
        with host.exclusive("keeper") as first:
            self.assertEqual(record.read_text(), str(os.getpid()))
            with patch.object(host.time, "monotonic", side_effect=[0, 3]), \
                    patch.object(host.os, "getpid", return_value=999), self.assertRaisesRegex(ValueError, "already_running"):
                host.keep()
            self.assertEqual(record.read_text(), str(os.getpid()))
            self.assertTrue(host.running("keeper"))
        self.assertTrue(first.closed)
        with host.exclusive("keeper") as other:
            self.assertTrue(host.running("keeper"))
        self.assertTrue(other.closed)
        self.assertFalse(host.running("keeper"))

    def test_failed_owner_record_does_not_exclude_the_next_keeper(self):
        with patch.object(host.os, "getpid", side_effect=OSError("cannot register")):
            try:
                host.hold("keeper", 2)
            except OSError as error:
                self.assertIn("cannot register", str(error))
                self.assertFalse(host.running("keeper"))
            else:
                self.fail("missing owner record")

    def test_a_service_restart_keeps_the_conversation(self):
        made = dict(observe=dict(session="s:1", block="b:1"), claude_session=dict(session="s:2", block="b:2"))
        host.store("sessions.json", made)
        host.store("console.json", dict(options=dict(observe=True, converse=""), direct=["claude_session"]))
        self.open("claude_session")
        with patch.object(host, "existing", return_value={"s:1", "s:2"}), patch.object(host, "end") as end, \
                patch.object(host, "ensure", side_effect=KeyboardInterrupt) as ensure:
            with self.assertRaises(KeyboardInterrupt):
                host.keep()
        self.assertEqual({c.args[0] for c in end.call_args_list}, {"observe", "converse", "codex_session"})
        self.assertEqual(host.load("sessions.json"), dict(claude_session=made["claude_session"]))
        self.assertTrue(ensure.call_args.args[0]["claude_session"])

    def test_opened_by_name_and_fully_stopped(self):
        calls = []

        def rex(*args, **kw):
            calls.append(args)
            reply = dict(sessions=[]) if args[0] == "ls" else dict(session_id="s:9", initial_windows=[dict(block_ids=["b:9"])])
            return subprocess.CompletedProcess(args, 0, json.dumps(reply))
        with patch.object(host, "rex", side_effect=rex), patch.object(host.time, "sleep"):
            host.ensure(dict(observe=False, converse="", codex_session=True))
            new = next(c for c in calls if c[0] == "new")
            self.assertEqual((new[1], Path(new[-2]).name, new[-1]), ("codex", "console_agent.py", "codex"))
            # Withdrawal also stops anything the agent left running after its terminal closed.
            (self.path / "state").write_text("active")
            host.end("codex_session", dict(session="s:9"))
        self.assertIn("--user stop millwright-codex-session.scope\n", self.log.read_text())
        self.open("codex_session")
        calls.clear()
        host.store("sessions.json", dict(codex_session=dict(session="s:9")))
        with patch.object(host, "rex", side_effect=rex), patch.object(host, "existing", return_value={"s:9"}):
            host.ensure(dict(observe=False, converse="", codex_session=True))
        self.assertEqual(calls, [])

    def own(self, body="exit 0"):
        """The operator's own Claude Code, so a test does not install one."""
        path = self.path / ".local/bin/claude"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
        return path

    def select(self, *agents, **extra):
        host.store("console.json", dict(extra, options=None, direct=[agent + "_session" for agent in agents]))

    def terminal(self, current="/none"):
        """Run the session program for Claude in a terminal of its own, with a chosen active release."""
        # The suite may be threaded. Acquire the controlling terminal inside a fresh interpreter.
        terminal, slave = os.openpty()
        self.addCleanup(os.close, terminal)
        program = """
import os, signal, sys
os.login_tty(os.dup(0))
signal.signal(signal.SIGINT, signal.SIG_DFL)
sys.path.insert(0, sys.argv[1])
import console_agent as agent, console_host as host
host.PATH = sys.argv[2] + ":" + host.PATH
host.CURRENT = host.Path(sys.argv[3])
agent.main("claude")
"""
        try:
            process = subprocess.Popen([sys.executable, "-IB", "-c", program, str(ROOT / "scripts"),
                                        str(self.tools), str(current)],
                                       stdin=slave, stdout=slave, stderr=slave, umask=0o077)
        finally:
            os.close(slave)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.seen = b""

        def until(count, text=b"Press Enter"):
            deadline = time.monotonic() + 15
            while self.seen.count(text) < count and time.monotonic() < deadline:
                if select.select([terminal], [], [], 0.2)[0]:
                    try:
                        self.seen += os.read(terminal, 4096)
                    except OSError:
                        break
            self.assertEqual(self.seen.count(text), count, self.seen)
        return process, terminal, until

    def pump(self, terminal, seconds):
        """Let the program run while reading its output. macOS holds a program back until someone does."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if select.select([terminal], [], [], 0.05)[0]:
                self.seen += os.read(terminal, 4096)

    def finish(self, process, terminal):
        """Wait for the program to end. macOS waits for unread output before it lets one exit."""
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if select.select([terminal], [], [], 0.1)[0]:
                try:
                    self.seen += os.read(terminal, 4096)
                except OSError:
                    pass
            if process.poll() is not None:
                return process.returncode
        self.fail("still running")

    def test_runs_in_a_real_terminal(self):
        # Suspends itself with the terminal in raw mode, then dies without restoring it.
        self.tool("systemd-run", 'case "$*" in *update*) exit 0;; esac; echo active > "$HOME/state"; '
                                 'echo "$PWD $@" >> "$HOME/ran"; stty raw -echo; printf "\\033[?1049h"; kill -STOP $$; '
                                 f"{sys.executable} -c 'import os; os.set_blocking(0, False)'; "
                                 'echo resumed >> "$HOME/ran"; kill -KILL $$')
        own = self.own().parent
        self.select("claude")
        (self.path / "operator").mkdir()
        (self.path / "operator/CLAUDE.md").write_text("mine")
        process, terminal, until = self.terminal()
        until(1)
        self.assertIn(b"\x1b[?1049l", self.seen)
        # Anything the agent left in its scope has been stopped before the operator is asked.
        self.assertEqual((self.path / "state").read_text(), "inactive\n")
        time.sleep(0.3)  # The prompt appears just before the program starts reading.
        os.write(terminal, b"\x1c\xff\r")  # Neither Ctrl-\\ nor bytes that are not text end the session.
        until(2)
        time.sleep(0.3)
        self.assertEqual((self.path / "ran").read_text().count("resumed"), 2)
        os.write(terminal, b"\x03")  # Ctrl-C asks again. Only a working terminal turns it into a signal.
        until(3)
        os.write(terminal, b"\x04")
        self.assertEqual(self.finish(process, terminal), 0)
        ran = (self.path / "ran").read_text().splitlines()
        self.assertEqual(ran, [f"{self.path}/operator --user --scope --quiet --collect "
                               "--unit=millwright-claude-session.scope -p MemoryMax=25% -p OOMPolicy=continue "
                               f"-p PartOf=rex.service -p TimeoutStopSec=10s -- {own}/claude --permission-mode auto",
                               "resumed"] * 2)
        self.assertEqual((self.path / "operator/CLAUDE.md").read_text(), "mine")
        self.assertIn("explicit approval", (self.path / "operator/AGENTS.md").read_text())

    def published(self, version, body="exit 0", member="package/vendor/x/bin/codex", digest=None):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            info = tarfile.TarInfo(member)
            info.mode, data = 0o755, f"#!/bin/sh\n{body}\n".encode()
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        archive = buffer.getvalue()
        proof = "sha512-" + base64.b64encode(digest or hashlib.sha512(archive).digest()).decode()

        def fetch(path, deadline, limit=0):
            return (archive if path.endswith(".tgz") else json.dumps(dict(version=version)).encode()
                    if path.endswith("latest") else json.dumps(dict(dist=dict(integrity=proof))).encode())
        return patch.object(console_update, "fetch", side_effect=fetch)

    def test_codex_updates_only_to_a_verified_build(self):
        env, own = dict(os.environ), self.path / ".local/share/millwright-codex/codex"
        theirs = self.path / ".local/bin/codex"
        theirs.parent.mkdir(parents=True)
        theirs.write_text("installed by the operator")
        with patch("builtins.print") as shown:
            with patch.object(console_update, "fetch", side_effect=OSError("offline")):
                self.assertEqual(console_update.update("codex", env), "codex")
            self.assertIn("installed version", shown.call_args.args[0])
            with self.published("1.0.0"):
                self.assertEqual(console_update.update("codex", env), str(own))
            first = own.resolve()
            for bad in (self.published("1.1.0", digest=b"x" * 64), self.published("1.2.0", body="exit 1"),
                        self.published("../../x"), self.published("1.3.0", member="../../escaped")):
                with self.subTest(bad=bad), bad:
                    self.assertEqual(console_update.update("codex", env), str(own))
                    self.assertEqual(own.resolve(), first)
            self.assertFalse(list(self.path.rglob("escaped")))
            for version in ("2.0.0", "3.0.0"):
                with self.published(version):
                    console_update.update("codex", env)
        self.assertIn("/3.0.0/", str(own.resolve()))
        # The version just replaced can still be open somewhere. Older ones are removed.
        self.assertEqual({p.name for p in own.parent.iterdir()}, {"2.0.0", "3.0.0", "codex"})
        with patch("builtins.print"):
            # An interrupted copy is replaced, and a failed update never opens one that does not run.
            own.resolve().write_text("")
            own.resolve().chmod(0o600)
            with patch.object(console_update, "fetch", side_effect=OSError("offline")):
                self.assertEqual(console_update.update("codex", env), "codex")
            with self.published("3.0.0"):
                self.assertEqual(console_update.update("codex", env), str(own))
        self.assertEqual(theirs.read_text(), "installed by the operator")

    def test_private_folder_and_current_version(self):
        self.assertEqual(agent_session.folder().stat().st_mode & 0o077, 0)
        env = dict(os.environ, PATH=f"{self.tools}:/usr/bin:/bin")
        with patch("builtins.print"), patch.dict(os.environ, env):
            self.assertEqual(console_update.update("claude", env), "claude")
            self.tool("claude", 'test "$*" = --version && exit; test "$*" = "install latest" && '
                                'mkdir -p "$HOME/.local/bin" && cp "$0" "$HOME/.local/bin/claude"')
            self.assertEqual(console_update.update("claude", env), str(self.path / ".local/bin/claude"))
            self.own("exit 1")
            self.tool("claude", "exit 1")
            self.assertEqual(console_update.update("claude", env), "claude")
        with self.assertRaisesRegex(ValueError, "unsupported_agent"):
            agent_session.main("bash")
        for agent in host.AGENTS:
            text = " ".join(agent_session.command(agent, agent))
            for part in ("bypass", "dangerous", "full-access", "never"):
                self.assertNotIn(part, text.lower())
        self.assertIn("--no-daemon", agent_session.command("codex", "codex"))

    def test_an_upgrade_ends_the_old_program_when_reopened(self):
        with patch("builtins.input", return_value=""), patch.object(host, "CURRENT", self.path / "none"):
            self.assertTrue(agent_session.reopen("claude"))
            host.CURRENT = self.path
            self.assertFalse(agent_session.reopen("claude"))

    def apply(self, **options):
        with patch.object(host, "systemctl"), patch.object(host.time, "sleep"), \
                patch.object(host, "rex", return_value=subprocess.CompletedProcess([], 0, '{"sessions": []}')):
            return host.operate(dict(mode="apply", instance=self.uuid, release=host.release(), options=options))

    def test_withdrawal_ends_every_agent_or_says_so(self):
        chosen = dict(observe=False, converse="", claude_session=True)
        self.assertEqual(self.apply(**chosen)["state"], "installed")
        # Release 1.37 reads this record after a rollback, so it must not find a choice it would reject.
        self.assertEqual(host.load("console.json"), dict(options=None, direct=["claude_session"], controller=self.uuid))
        ended = []
        off = dict(mode="disable", instance=self.uuid)
        with patch.object(host, "systemctl"), patch.object(host, "rex", return_value=subprocess.CompletedProcess([], 124, "", "")):
            with patch.object(host, "state", return_value="unknown"), self.assertRaisesRegex(ValueError, "session_not_ended"):
                host.operate(off)
            self.assertTrue(host.installed())
            # A session that was still starting must not open its agent now.
            self.assertFalse(agent_session.allowed("claude"))
            with patch.object(host, "stop", side_effect=lambda agent: ended.append(agent) or True):
                reply = host.operate(off)
        self.assertEqual((ended, reply["rex"], host.installed()), (["claude", "codex"], False, None))
        self.assertIn("claude_session", reply["ended"])

    def test_an_agent_ends_when_nothing_else_can_end_it(self):
        # No keeper or Rex takes part. The older release only deletes the record, or replaces the program.
        self.tool("systemd-run", 'case "$*" in *update*) exit 0;; esac; echo active > "$HOME/state"; echo opened; '
                                 'echo $$ > "$HOME/pid"; exec sleep 60')
        self.tool("systemctl", 'case "$*" in *update.scope*) echo inactive;; '
                               '*show*) cat "$HOME/state" 2>/dev/null || echo inactive;; '
                               '*stop*) kill -9 $(cat "$HOME/pid"); echo inactive > "$HOME/state";; esac')
        self.own()
        new, old = self.path / "new", self.path / "old"
        (new / "scripts").mkdir(parents=True)
        (new / "scripts/console_agent.py").touch()
        old.mkdir()
        current = self.path / "current"

        def rollback():
            current.unlink()
            current.symlink_to(old)
        for withdraw in ((host.home() / "console.json").unlink, rollback, lambda: self.select("codex"),
                         lambda: self.select("claude", closing=True)):
            self.select("claude")
            current.unlink(missing_ok=True)
            current.symlink_to(new)
            process, terminal, until = self.terminal(current)
            until(1, b"opened")
            withdraw()
            self.finish(process, terminal)
            lock = host.hold("claude_session", 2)  # A child that is just starting can share it for a moment.
            self.assertTrue(lock)
            lock.close()
            with self.assertRaises(ProcessLookupError):
                os.kill(int((self.path / "pid").read_text()), 0)
            # A session that Rex only starts now finds the same answer and opens nothing.
            process, terminal, _ = self.terminal(current)
            self.assertEqual(self.finish(process, terminal), 0)
            self.assertNotIn(b"opened", self.seen)

    def test_an_update_can_be_skipped(self):
        self.tool("systemd-run", 'case "$*" in *update.scope*) exec sleep 60;; esac; echo opened >> "$HOME/ran"')
        self.own()
        self.select("claude")
        process, terminal, until = self.terminal()
        until(1, b"to skip")
        self.pump(terminal, 0.5)
        for _ in range(12):  # Pressed again while the version is checked and while the agent closes.
            os.write(terminal, b"\x03")
            self.pump(terminal, 0.02)
        self.pump(terminal, 1.5)
        # Some of those keys can have reached the agent. The session survived them all and opens it again.
        (self.path / "ran").unlink(missing_ok=True)
        os.write(terminal, b"\r")
        until(2, b"to skip")
        self.pump(terminal, 0.5)
        os.write(terminal, b"\x03")
        self.pump(terminal, 1.5)
        self.assertEqual((self.path / "ran").read_text(), "opened\n")
        os.write(terminal, b"\x04")
        self.assertEqual(self.finish(process, terminal), 0)

    def test_opens_nothing_it_may_not_or_cannot_confirm(self):
        shown = []
        for stopped, allowed in ((False, True), (True, False)):
            with patch.object(agent_session.termios, "tcgetattr"), patch.object(host, "stop", return_value=stopped), \
                    patch.object(console_update, "update", return_value="claude"), \
                    patch.object(agent_session, "allowed", return_value=allowed), \
                    patch.object(agent_session.subprocess, "Popen", side_effect=AssertionError("opened")), \
                    patch("builtins.print", side_effect=lambda text="", **kw: shown.append(text)):
                agent_session.run("claude", {})
        self.assertEqual(len(shown), 1)
        self.assertIn("not confirmed", shown[0])

    def test_a_slow_download_ends_at_the_deadline(self):
        class Trickle(io.BytesIO):
            def read1(self, size):
                time.sleep(0.05)
                return b"x"
        start = time.monotonic()
        with patch.object(console_update.urllib.request, "urlopen", return_value=Trickle()), \
                self.assertRaisesRegex(ValueError, "slow"):
            console_update.fetch("x", start + 0.5)
        self.assertLess(time.monotonic() - start, 3)

    def test_a_rollback_is_finished_after_a_failure(self):
        attempts = []

        def end(key, made):
            attempts.append(key)
            if len(attempts) < 3:
                raise ValueError("session_not_ended")
        with patch.object(host, "end", side_effect=end), patch.object(host.time, "sleep"):
            host.retire(["claude", "codex"])
        self.assertEqual(attempts, ["claude_session", "codex_session"] * 2)

    def test_an_older_operator_reads_the_parts_it_knows(self):
        host.store("console.json", dict(options=dict(observe=True, converse=""), direct=["claude_session"]))
        with patch.object(host, "observed", return_value=dict(ok=True, reason="observed")):
            self.assertTrue(host.status(dict(observe=True, converse=""), "a" * 32, False)["observe"]["ok"])
            # A current operator without a record of the direct session must not see everything as fine.
            self.assertFalse(host.status(dict(observe=True, converse=""), "a" * 32)["observe"]["ok"])
        self.assertEqual(host.status(dict(observe=False, converse="claude"), "a" * 32, False)["converse"]["reason"],
                         "not_installed")

    def test_unresponsive_rex_is_a_failed_call(self):
        self.tool("rex", "sleep 5")
        self.assertEqual(host.rex("ls", timeout=0.2).returncode, 124)
        self.tool("rex", "exit 1")
        self.assertIsNone(host.existing())

    def test_a_rollback_ends_what_the_older_release_cannot(self):
        host.store("console.json", dict(options=dict(observe=True, converse=""), direct=["claude_session"]))
        old = self.path / "old"
        (old / "scripts").mkdir(parents=True)
        for present, expected in ((True, []), (False, ["claude_session", "codex_session"])):
            if present:
                (old / "scripts/console_agent.py").touch()
            else:
                (old / "scripts/console_agent.py").unlink()
            ended = []
            host.store("sessions.json", dict(claude_session=dict(session="s:1")))
            with patch.object(host, "CURRENT", old), patch.object(host, "existing", return_value=set()), \
                    patch.object(host, "end", side_effect=lambda key, made: ended.append(key)):
                host.keep()
            # The keeper first ends the sealed sessions and an unselected direct one, as on every start.
            self.assertEqual(ended, ["observe", "converse", "codex_session", *expected])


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
