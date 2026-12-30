"""Per-factory release eligibility across admission, recovery and the operator interfaces."""
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import test_factory_updates as fixtures
from test_factory_updates import OLD, NEW, NEXT
from test_update_windows import BACKUP, NOON, PROOF, SUNDAY
import factory_updates as operator
import priority_job as jobs
import update_host as host
from factory_common import Invalid, encode, example, save, sha
from helper import BIN


class Host(fixtures.UpdateFixture):
    def prepare_hold(self, **kwargs):
        (self.prefix / "current").symlink_to(self.prefix / "versions" / OLD)
        host.write(self.prefix / "update.py", host.SOURCE.read_bytes())
        self.instance["uuid"] = "one"
        return dict(dict(reason="Delayed archive", operator="alice:500", controller="one",
                         until=None, healthy=False), **kwargs)

    def apply_hold(self, action, previous=None):
        return host.hold_readback(self.prefix, host.set_eligibility(self.prefix, previous, action))

    def test_eligibility_declines_signed_offers_without_pausing_work(self):
        action = self.prepare_hold()
        r = self.apply_hold(action)
        self.assertEqual((r["state"], r["active"], r["action"]), ("held", OLD, action))
        prior = (self.prefix / "eligibility.json").read_bytes()
        with self.published(signed_version="millwright 2.0.0") as fetch:
            self.assertEqual(self.outcome(), "waiting")
            self.assertFalse(any(url.args[0].endswith(".tar.gz") for url in fetch.call_args_list))
        row = host.status(self.prefix)
        self.assertEqual(row["eligibility"]["declined"]["release"], NEW)
        self.assertEqual(operator.readiness("forge", row)[4], "restricted")
        with self.published(name="next", version="2.1.0", sequence=3, signer="bad"):
            self.assertEqual(self.outcome(), "untrusted_signer")
        with self.published(name="next", version="2.1.0", sequence=3, signed_version="millwright 2.1.0"):
            self.assertEqual(self.outcome(), "waiting")
        with self.published(signed_version="millwright 2.0.0"):
            self.assertEqual(self.outcome(), "waiting")
        self.assertEqual(host.status(self.prefix)["eligibility"]["declined"]["release"], NEXT)
        self.assertEqual((prior, self.calls(), self.trace), ((self.prefix / "eligibility.json").read_bytes(), [], []))
        self.assertFalse((self.prefix / "updates.json").exists())
        self.assertEqual(self.apply_hold(action)["revision"], r["revision"])

    def test_eligibility_keeps_manual_pause_rollback_and_off_choice(self):
        action = self.prepare_hold()
        self.instance.update(paused=True, rev=4)
        self.install(pinned=True, previous=NEXT)
        host.choose(self.prefix, False)
        path = self.prefix / "updates.json"
        off = path.read_bytes()
        held = self.apply_hold(action)
        self.assertEqual((held["state"], self.outcome()), ("held", "off"))
        self.assertEqual(host.status(self.prefix)["eligibility"]["state"], "held")
        release = dict(action, reason=None, operator="bob:501")
        self.assertEqual(self.apply_hold(release, held["revision"])["state"], "released")
        self.assertEqual(path.read_bytes(), off)
        path.unlink()  # Simulate the default without using --on, which explicitly lifts a rollback pin.
        with self.published():
            self.assertEqual(self.outcome(), "pinned_by_rollback")
        self.assertEqual((self.trace, self.instance["paused"], self.calls()), ([], True, []))
        with self.assertRaises(ValueError):
            self.apply_hold(action)

    def test_eligibility_during_download_never_starts_a_pause(self):
        action = self.prepare_hold()
        response = []
        with self.published(during=lambda: response.append(self.apply_hold(action))):
            self.assertEqual(self.outcome(), "waiting")
        self.assertEqual((response[0]["state"], response[0]["waiting"]), ("pending", "updater"))
        self.assertEqual(host.status(self.prefix)["eligibility"]["state"], "held")
        self.assertEqual((self.calls(), self.trace), ([], []))

    def test_eligibility_during_admitted_install_awaits_stable_new_version(self):
        action = self.prepare_hold()
        response, real = [], subprocess.run

        def run(args, *rest, **kw):
            if self.prefix / "recovery.py" in args:
                response.append(self.apply_hold(action))
            return real(args, *rest, **kw)
        with self.published(), patch.object(host.subprocess, "run", run):
            self.assertEqual(self.outcome(), "updated")
        self.assertEqual((self.calls(), self.trace), (["new"], ["pause", "resume"]))
        self.assertEqual((response[0]["state"], response[0]["waiting"]), ("pending", "updater"))
        self.assertEqual(host.status(self.prefix)["eligibility"]["state"], "pending")
        path = self.prefix / "versions" / NEW / "scripts"
        path.mkdir(parents=True)
        (path / "update_host.py").write_bytes(host.SOURCE.read_bytes())
        (self.prefix / "current").unlink()
        (self.prefix / "current").symlink_to(path.parent)
        self.running = OLD
        self.assertEqual(host.status(self.prefix)["eligibility"]["waiting"], "serving")
        self.running = NEW
        self.instance["uuid"] = "one"
        self.assertEqual(host.status(self.prefix)["eligibility"]["active"], NEW)
        with self.published(name="next", sequence=3):
            self.assertEqual(self.outcome(), "waiting")
        self.assertEqual(self.calls(), ["new"])

    def test_eligibility_survives_an_orphaned_installer_and_restart(self):
        action = self.prepare_hold()
        with (self.prefix / ".lock").open("a") as f:
            host.fcntl.flock(f, host.fcntl.LOCK_EX)
            result = self.apply_hold(action)
            self.assertEqual(result["waiting"], "installer")
        self.install(switch=dict(target=NEW))
        self.assertEqual(host.status(self.prefix)["eligibility"]["waiting"], "serving")
        self.install(switch=None)
        host.record(self.prefix, dict(workers=NEW))
        self.assertEqual(host.status(self.prefix)["eligibility"]["waiting"], "settlement")
        host.record(self.prefix, dict(workers=OLD))
        self.install(previous=NEW)
        read = host.status(self.prefix)
        self.assertEqual(read["eligibility"]["waiting"], "rollback_updater")
        self.assertIn("Waiting cannot upgrade", operator.readiness("forge", read)[2])
        with self.published():
            self.assertEqual(self.outcome(), "waiting")
        self.assertEqual((self.calls(), self.trace), ([], []))
        self.install(previous=None)
        host.ensure(self.prefix)
        self.assertEqual(host.status(self.prefix)["eligibility"]["state"], "held")
        with self.published():
            self.assertEqual(self.outcome(), "waiting")
        self.assertEqual(self.trace, [])

    def test_eligibility_deadline_requires_a_check_and_survives_clock_reversal(self):
        now = int(time.time())
        action = self.prepare_hold(until=now + 300)
        with patch.object(host.time, "time", return_value=now):
            first = self.apply_hold(action)
        with self.published(), patch.object(host.time, "time", return_value=now + 299):
            self.assertEqual(self.outcome(), "waiting")
        with self.published(), patch.object(host.time, "time", return_value=now + 300):
            self.assertEqual(host.status(self.prefix)["eligibility"]["state"], "held")
            self.assertEqual(self.outcome(), "updated")
        with patch.object(host.time, "time", return_value=now):
            replay = self.apply_hold(action)
        self.assertEqual((replay["revision"], replay["state"], replay["ended"]),
                         (first["revision"], "released", now + 300))

    def test_eligibility_does_not_force_a_drain_after_an_outage_during_hold(self):
        start = int(time.time())
        end = start + host.PATIENCE + 1
        action = self.prepare_hold(until=end)
        self.assertEqual(self.busy_check(start), "waiting")
        self.apply_hold(action)
        with patch.object(host, "fetch", side_effect=OSError("offline")):
            self.assertEqual(self.outcome(), "check_failed")
        self.assertEqual(self.busy_check(end), "waiting")
        self.assertEqual(host.history(self.prefix)["behind"], end)
        self.assertEqual((self.trace, self.calls()), ([], []))

    def test_eligibility_does_not_hide_a_release_failure_or_override_a_pin(self):
        action = self.prepare_hold()
        self.apply_hold(action)
        for reason, change in (("release_failed_here", dict(failure=dict(release=NEW, when=7))),
                               ("pinned_by_rollback", dict(pinned=True, previous=NEXT, failure={})),
                               ("release_withdrawn", dict(pinned=False, previous=None, sequence=3))):
            self.install(**change)
            with self.published(signed_version="millwright 2.0.0"):
                self.assertEqual(self.outcome(), reason)
            row = host.status(self.prefix)
            self.assertEqual(row["eligibility"]["state"], "held")
            self.assertEqual(operator.readiness("forge", row)[1], reason)
        self.assertEqual((self.trace, self.calls()), ([], []))

    def test_eligibility_health_requires_a_new_alert_free_read_of_the_same_controller(self):
        action = self.prepare_hold(healthy=True)
        self.apply_hold(action)
        now = int(time.time())
        good = dict(alerts=[], storage=dict(paused=False), time=now)

        def reply(prefix, op, *a, **kw):
            if op == "health":
                self.assertEqual(a, ("--controller",))
                return report
            return self.answer(prefix, op, *a, **kw)
        self.ask.side_effect = reply
        with self.published(), patch.object(host.time, "time", return_value=now):
            for report in (None, {}, dict(good, alerts=[["low_disk"]]), dict(good, storage=dict(paused=True)),
                           dict(good, time=now - 1), dict(good, time=now + 1)):
                self.assertEqual(self.outcome(), "waiting")
            report = good
            self.instance["paused"] = True
            self.assertEqual(self.outcome(), "waiting")
            self.instance.update(paused=False, uuid="another")
            self.assertEqual(self.outcome(), "waiting")
            self.assertEqual((self.trace, self.calls()), ([], []))
            self.instance["uuid"] = "one"
            self.assertEqual(self.outcome(), "updated")
        self.assertEqual(host.status(self.prefix)["eligibility"]["state"], "released")

    def test_eligibility_unknown_or_corrupt_decision_never_admits_an_update(self):
        action = self.prepare_hold()
        self.apply_hold(action)
        path = self.prefix / "eligibility.json"
        data = json.loads(path.read_bytes())
        for bad in (dict(data, ended=int(time.time())), dict(data, action=dict(action, reason="changed")), None):
            if bad:
                host.store(path, bad)
            else:
                path.unlink()
            with self.published():
                self.assertEqual(self.outcome(), "unreadable_hold")
            self.assertEqual(host.status(self.prefix)["eligibility"]["waiting"], "unreadable")
        self.assertEqual((self.trace, self.calls()), ([], []))

    def test_eligibility_stale_updater_and_controller_drift_cannot_confirm(self):
        action = self.prepare_hold()
        self.apply_hold(action)
        host.write(self.prefix / "update.py", host.SOURCE.read_bytes() + b"\n# stale copy\n")
        self.assertEqual(host.hold_readback(self.prefix)["waiting"], "updater_copy")
        host.write(self.prefix / "update.py", host.SOURCE.read_bytes())
        self.instance["uuid"] = "other"
        self.assertEqual(host.hold_readback(self.prefix)["waiting"], "controller")
        self.instance["uuid"] = "one"
        with patch.object(host, "ask", side_effect=OSError("down")):
            self.assertEqual(host.hold_readback(self.prefix)["state"], "pending")
        self.assertEqual(host.hold_readback(self.prefix)["state"], "held")

    def test_eligibility_lost_first_marker_needs_replay_before_confirmation(self):
        action = self.prepare_hold()
        write = host.write

        def stop(path, data):
            if path.name == ".eligibility-used":
                raise OSError("first marker not persisted")
            write(path, data)
        with patch.object(host, "write", side_effect=stop), self.assertRaises(OSError):
            self.apply_hold(action)
        original = (self.prefix / "eligibility.json").read_bytes()
        read = host.status(self.prefix)["eligibility"]
        self.assertEqual((read["state"], read["waiting"]), ("pending", "confirmation"))
        with self.published():
            self.assertEqual(self.outcome(), "unreadable_hold")
        self.assertEqual(self.apply_hold(action)["state"], "held")
        self.assertEqual(original, (self.prefix / "eligibility.json").read_bytes())
        self.assertEqual((self.trace, self.calls()), ([], []))

    def test_eligibility_unconfirmed_directory_sync_blocks_even_after_release_rename(self):
        action = self.prepare_hold()
        sync = os.fsync

        def stop(fd):
            if os.path.samestat(os.fstat(fd), self.prefix.stat()):
                raise OSError("directory unavailable")
            sync(fd)
        previous = None
        for request, state in ((action, "held"), (dict(action, reason=None), "released")):
            with patch.object(os, "fsync", side_effect=stop):
                with self.assertRaises(OSError):
                    self.apply_hold(request, previous)
                pending = host.status(self.prefix)["eligibility"]
                self.assertEqual((pending["state"], pending["waiting"]), ("pending", "confirmation"))
                with self.published():
                    self.assertEqual(self.outcome(), "unreadable_hold")
                self.assertEqual((self.trace, self.calls()), ([], []))
            confirmed = host.hold_readback(self.prefix)
            self.assertEqual((confirmed["state"], confirmed["revision"]), (state, pending["revision"]))
            self.assertEqual(self.apply_hold(request, previous), confirmed)
            previous = confirmed["revision"]
        with self.published():
            self.assertEqual(self.outcome(), "updated")
        self.assertEqual(self.calls(), ["new"])

    def test_eligibility_release_waits_for_the_reserved_backup_proof(self):
        now = NOON - 301
        host.time.time = lambda: now
        action = self.prepare_hold(until=NOON)
        self.apply_hold(action)
        schedule = host.configure_windows(self.prefix, None, [BACKUP])
        with patch.object(jobs, "time", host.time), self.published():
            with jobs.priority_job(self.prefix, "backup", SUNDAY) as confirm:
                confirm(PROOF)
            now += 1
            self.assertEqual(self.outcome(), "update_window")
            now = NOON + 5
            with jobs.priority_job(self.prefix, "backup", NOON) as confirm:
                self.assertEqual(self.outcome(), "update_window")
                self.assertEqual(host.hold_readback(self.prefix)["state"], "held")
                self.assertFalse(self.calls() or self.trace)
                confirm(PROOF)
            self.assertEqual(host.windows(self.prefix), schedule)
            with patch.object(host, "busy", return_value=True):
                self.assertEqual(self.outcome(), "waiting")
            self.assertEqual(host.hold_readback(self.prefix)["state"], "released")
        self.assertEqual((self.calls(), self.trace), ([], []))

    def test_eligibility_replaced_while_checking_health_cannot_be_ended_by_the_old_read(self):
        action = self.prepare_hold(healthy=True)
        first = self.apply_hold(action)
        replacement = dict(action, healthy=False, reason="Wait for the next archive")

        def reply(prefix, op, *args, **kwargs):
            if op == "health":
                ended = self.apply_hold(dict(action, healthy=False, reason=None), first["revision"])
                self.apply_hold(replacement, ended["revision"])
                return dict(alerts=[], storage=dict(paused=False), time=int(host.time.time()))
            return self.answer(prefix, op, *args, **kwargs)
        self.ask.side_effect = reply
        with self.published(signed_version="millwright 2.0.0"):
            self.assertEqual(self.outcome(), "waiting")
        current = host.hold_readback(self.prefix)
        self.assertEqual((current["state"], current["action"]), ("held", replacement))
        self.assertEqual(current["revision"], current["declined"]["revision"])
        self.assertEqual((self.trace, self.calls()), ([], []))


class Activation(fixtures.SignedFeed):
    def test_eligibility_admitted_signed_switch_and_rollback_are_reported_separately(self):
        old, _ = self.feed(1, windows=True)
        self.apply()
        host.write(self.prefix / "update.py", (self.prefix / "current/scripts/update_host.py").read_bytes())
        new, _ = self.feed(2, windows=True)
        action = dict(reason="Inspect", operator="alice:1", controller="one", healthy=False, until=None)
        switch = self.installer.switch
        replies = []

        def request(prefix, target):
            self.assertEqual((prefix, target), (self.prefix, new))
            self.assertEqual(host.load(prefix / "install.json", {})["switch"]["target"], new)
            row = host.set_eligibility(prefix, None, action)
            replies.append(host.hold_readback(prefix, row))
            switch(prefix, target)
        serving = self.enterContext(patch.object(host, "serving", return_value=old))
        self.enterContext(patch.object(host, "ask", return_value=dict(uuid="one", paused=False, rev=1)))
        with (self.prefix / ".lock").open("a") as lock, patch.object(self.installer, "switch", request):
            # The parent updater has exited. The installer alone owns the last lock.
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.apply()["active"], new)
        self.assertEqual([(r["state"], r["waiting"]) for r in replies], [("pending", "installer")])
        self.assertEqual(host.hold_readback(self.prefix)["waiting"], "serving")
        serving.return_value = new
        current = host.hold_readback(self.prefix)
        self.assertEqual((current["state"], current["active"]), ("held", new))
        failed = self.apply("rollback", failed=new)
        self.assertTrue(failed["pinned"])
        self.assertEqual(failed["failure"]["release"], new)
        self.assertEqual(host.hold_readback(self.prefix)["waiting"], "serving")
        serving.return_value = old
        self.assertEqual(host.hold_readback(self.prefix), dict(current, active=old))
        self.assertFalse((self.prefix / "updates.json").exists())


class Operator(fixtures.OperatorFixture):
    def test_eligibility_installed_entry_points_share_a_single_decision(self):
        # Exercise the launcher, operator RPC and MCP wire format. Substitute only the transport and
        # the service identity that would normally come from a running Linux installation.
        work = self.path.parent.resolve()
        prefix = work / "platform"
        scripts = prefix / "versions" / OLD / "scripts"
        scripts.mkdir(parents=True)
        (prefix / "current").symlink_to(scripts.parent)
        code = Path(host.__file__).read_bytes().replace(b'if __name__ == "__main__":', (
            "find = lambda: Path(__file__).parent\n"
            f"serving = lambda prefix: {OLD!r}\n"
            "ask = lambda *a, **kw: dict(uuid='one', paused=False, rev=1)\n"
            'if __name__ == "__main__":').encode())
        (scripts / "update_host.py").write_bytes(code)
        host.store(prefix / "install.json", dict(active=OLD, healthy=OLD))
        (prefix / "update.py").write_bytes(code)
        c = dict(example("ssh"), host="hold-fixture", prefix=str(prefix))
        self.path.chmod(0o700)
        save(self.path / "factory.json", c)
        save(self.path / "deployment.json", dict(name="forge", controller="one", instance="one", config=sha(encode(c))))
        transport = work / "ssh"
        transport.write_text("#!/bin/sh\nset -eu\n[ \"$#\" = 7 ] && [ \"$6\" = hold-fixture ] || exit 2\n"
                             "exec /bin/sh -c \"$7\"\n")
        transport.chmod(0o700)
        env = dict(PATH=f"{work}:{os.environ['PATH']}", HOME=str(work), MW_OPERATOR_HOME=str(work))

        def cli(*args, data=b""):
            p = subprocess.run([BIN, "factory", *args], env=env, input=data, cwd=work, capture_output=True, timeout=30)
            self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
            return p.stdout

        def mcp(name, args, digest=None):
            msgs = [dict(id=1, method="initialize", params=dict(protocolVersion="2025-06-18", capabilities={},
                        clientInfo=dict(name="test", version="1"))), dict(method="notifications/initialized"),
                    dict(id=2, method="tools/call", params=dict(name=name, arguments=args))]
            raw = b"".join(encode(dict(jsonrpc="2.0", **m)) + b"\n" for m in msgs)
            flags = ["--approve-hold", digest] if digest else []
            replies = cli("mcp", "--name", "forge", "--remote", "--update-holds", *flags, data=raw)
            reply = json.loads(replies.splitlines()[-1])["result"]
            self.assertFalse(reply["isError"], reply)
            return reply["structuredContent"]

        reason = "Verify today's upload & receipt"
        opts = ["updates", "forge", "--hold", "--reason", reason]
        digest = json.loads(cli(*opts))["result"]["plan_sha256"]
        self.assertEqual(mcp("factory_update_hold", dict(reason=reason))["plan_sha256"], digest)
        self.assertFalse((prefix / "eligibility.json").exists())
        held = mcp("factory_update_hold", dict(reason=reason), digest)
        self.assertEqual((held["state"], held["active"], held["reason"]), ("held", OLD, reason))
        self.assertEqual(held, mcp("factory_update_eligibility", {}))
        self.assertEqual(json.loads(cli(*opts, "--approve", digest))["result"]["eligibility"]["revision"],
                         held["revision"])
        release = encode(dict(schema=1, op="updates.release", args={}))
        plan = json.loads(cli("updates", "forge", "--rpc", data=release))["result"]
        end = json.loads(cli("updates", "forge", "--rpc", "--approve", plan["plan_sha256"], data=release))
        self.assertEqual(end["result"]["eligibility"]["state"], "released")
        self.assertEqual(mcp("factory_update_eligibility", {})["state"], "released")
        self.assertFalse((work / ".millwright").exists())

    def eligibility_client(self):
        import factory

        self.platform = self.path / "host"
        self.platform.mkdir()
        self.sent = []

        def deliver(c, receipt, command):
            self.sent.append(command)
            words = command.split()
            with patch.object(host, "find", return_value=self.platform), patch.object(sys, "argv", ["up", *words]):
                return host.main(words[0])

        def call(*args, payload=None):
            stdin = io.TextIOWrapper(io.BytesIO(payload or b""))
            with patch.object(sys, "argv", ["factory", "updates", "forge", *args]), \
                    patch.object(sys, "stdin", stdin), patch.object(operator, "ask", side_effect=deliver):
                return operator.updates(self.path, self.config, factory.parse())
        return call

    def test_eligibility_operator_uses_the_same_approval_for_cli_and_rpc(self):
        call = self.eligibility_client()
        opts = ("--hold", "--reason", "Observe next job", "--until-healthy")
        q = encode(dict(schema=1, op="updates.hold", args=dict(reason=opts[2], until_healthy=True)))
        plan = call(*opts)
        self.assertEqual(plan, call("--rpc", payload=q))
        self.assertEqual(self.sent, ["eligibility"] * 2)
        self.assertFalse(list(self.platform.iterdir()))
        digest = plan["plan_sha256"]
        with self.assertRaisesRegex(Invalid, "approval_mismatch"):
            call("--hold", "--reason", opts[2], "--approve", digest)
        first = call("--rpc", "--approve", digest, payload=q)
        self.assertEqual(first["eligibility"]["state"], "pending")
        self.assertEqual(first, call(*opts, "--approve", digest))
        self.assertEqual(first, call("--rpc", payload=encode(dict(schema=1, op="updates.eligibility", args={}))))
        plan2 = call("--release-hold")
        release = encode(dict(schema=1, op="updates.release", args={}))
        self.assertEqual(plan2, call("--rpc", payload=release))
        self.assertEqual(call("--release-hold", "--approve", plan2["plan_sha256"])["eligibility"]["state"], "released")
        with self.assertRaisesRegex(Invalid, "approval_mismatch"):
            call(*opts, "--approve", digest)
        self.assertNotEqual(call(*opts)["plan_sha256"], digest)

    def test_eligibility_operator_rejects_extra_fields_and_bad_deadlines(self):
        call = self.eligibility_client()
        for opts in (("--hold",), ("--hold", "--reason", " "), ("--on", "--reason", "why"),
                     ("--release-hold", "--until-healthy"), ("--hold", "--reason", "a\nb"),
                     ("--hold", "--reason", "x", "--until", "2027-01-01"),
                     ("--hold", "--reason", "x", "--until", "2029-02-29T00:00:00Z")):
            with self.assertRaises(Invalid):
                call(*opts)
        request = dict(schema=1, op="updates.hold", args=dict(reason="Job"))
        for q in (dict(request, approve="0" * 64), dict(request, schema=True), dict(request, op="updates.on"),
                  dict(request, args=dict(reason="Job", until_healthy=1)),
                  dict(request, args=dict(reason="Job", until=None)),
                  dict(request, args=dict(reason="Job", operator="other")), dict(request, name="other"),
                  dict(request, args=dict(reason="Job", until="2098-01-01T00:00:00Z", until_healthy=True))):
            with self.assertRaises(Invalid):
                call("--rpc", payload=encode(q))
        with self.assertRaises(Invalid):
            call("--rpc", payload=b'{"schema":1,"op":"updates.release","args":{},"args":{}}')
        self.assertEqual(self.sent, [])
        with self.assertRaisesRegex(Invalid, "hold_deadline_passed"):
            call("--hold", "--reason", "Past", "--until", "2000-01-01T00:00:00Z")
        proposal = call("--hold", "--reason", "Future", "--until", "2099-01-01T00:00:00Z")
        self.assertEqual(proposal["proposal"]["action"]["until"], 4070908800)

    def test_eligibility_mcp_requires_separate_scope_and_launch_approval(self):
        import operator_agent as agent
        from factory_common import private
        call = self.eligibility_client()
        opts = ("--hold", "--reason", "Job")
        plan = call(*opts)
        approve = plan["plan_sha256"]
        request = "factory_update_hold"
        for scope in (agent.Operator("forge", False), agent.Operator("forge", True)):
            self.assertNotIn(request, scope.tools)
            with self.assertRaises(agent.ToolError):
                scope.invoke(request, {"reason": "Job"})
        agent_home = self.path.parent
        self.path.chmod(0o700)
        private(self.path)
        save(self.path / "factory.json", self.config)
        calls = []

        def invoke(command, input, **kw):
            self.assertEqual(command[3:6], ["updates", "forge", "--rpc"])
            calls.append(command[6:])
            data = call(*command[5:], payload=input)
            return SimpleNamespace(returncode=0, stdout=encode(dict(ok=True, result=data)))

        def query(scope, op=request, **fields):
            reply = scope.invoke(op, fields)
            return json.loads(reply["content"][0]["text"])
        preview = agent.Operator("forge", True, True)
        live = agent.Operator("forge", True, True, approve)
        self.assertTrue(preview.tools[request]["annotations"]["readOnlyHint"])
        self.assertFalse(live.tools[request]["annotations"]["readOnlyHint"])
        with patch.dict(os.environ, MW_OPERATOR_HOME=str(agent_home)), patch.object(agent.subprocess, "run", invoke):
            for field in ("name", "operator", "approve", "path"):
                with self.assertRaises(agent.ToolError):
                    query(preview, reason="Job", **{field: approve})
            self.assertFalse(calls)
            self.assertEqual(query(preview, reason="Job")["plan_sha256"], approve)
            self.assertFalse(list(self.platform.iterdir()))
            with self.assertRaises(agent.ToolError):
                query(live, reason="Changed")
            self.assertFalse(list(self.platform.iterdir()))
            pending = query(live, reason="Job")
            self.assertEqual(pending["state"], "pending")
            self.assertNotIn("controller", pending)
            self.assertEqual(query(live, "factory_update_eligibility"), pending)
            self.assertEqual(calls, [[], ["--approve", approve], ["--approve", approve], []])
            with self.assertRaises(agent.ToolError):
                query(live, "factory_update_release")
            end = query(preview, "factory_update_release")["plan_sha256"]
            enabled = agent.Operator("forge", True, True, end)
            self.assertEqual(query(enabled, "factory_update_release")["state"], "released")

    def test_eligibility_rejects_inconsistent_receipts_before_reporting_success(self):
        call = self.eligibility_client()
        args = ("--hold", "--reason", "Verify the next cycle")
        digest = call(*args)["plan_sha256"]
        row = call(*args, "--approve", digest)["eligibility"]
        operator.check_decision(row, "one")
        for bad in (dict(row, state="held"), dict(row, state="released"), dict(row, waiting="unrecognized"),
                    dict(row, at="text"), dict(row, at=True), dict(row, ended=row["at"]),
                    dict(row, revision="0" * 64), dict(row, action=dict(row["action"], healthy=0)),
                    dict(row, previous="1" * 64), dict(row, extra=True)):
            with self.assertRaisesRegex(Invalid, "hold_unconfirmed"):
                operator.check_decision(bad, "one")
        with self.assertRaisesRegex(Invalid, "changed_controller"):
            operator.check_decision(row, "another")
        with patch.object(operator, "ask", side_effect=[dict(state="released", revision=None), row,
                                                         dict(row, state="held")]):
            with self.assertRaisesRegex(Invalid, "hold_unconfirmed"):
                operator.update_eligibility(self.path, self.config,
                    dict(config=sha(encode(self.config)), controller="one", instance="i-1"),
                    ("hold", {"reason": args[2]}), digest)
