"""Exercise the public CLI inside a private workstation with no controller."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from helper import BIN, ROOT


class OperatorAgent(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.env = dict(PATH=os.environ["PATH"], HOME=str(self.home), AWS_EC2_METADATA_DISABLED="true")
        self.state = self.home / ".millwright-operator"

    def cli(self, *args, data="", ok=True):
        proc = subprocess.run([BIN, "factory", *args], input=data, text=True, cwd=self.home,
                              capture_output=True, env=self.env, timeout=15)
        self.assertEqual(proc.returncode == 0, ok, proc.stdout + proc.stderr)
        self.assertFalse((self.home / ".millwright").exists())
        return proc.stdout

    def test_install(self):
        before = json.loads(self.cli("agent"))["result"]
        self.assertIsNone(before["mcp"]["name"])
        self.assertFalse(list(self.home.iterdir()))
        skill = ROOT / "skills/millwright-operator/SKILL.md"
        for client, base in (("codex", ".agents"), ("claude", ".claude")):
            target = self.home / base / "skills/millwright-operator/SKILL.md"
            self.assertEqual(before["skills"][client]["path"], str(target))
            self.assertEqual(before["skills"][client]["state"], "create")
            args = ("agent", "--install", "--client", client, "--name", "forge")
            info = json.loads(self.cli(*args))["result"]
            self.assertEqual(info["skills"][client]["state"], "installed")
            self.assertEqual(target.read_bytes(), skill.read_bytes())
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            previous = target.stat().st_mtime_ns
            self.assertEqual(json.loads(self.cli(*args))["result"]["skills"][client]["state"], "current")
            self.assertEqual(target.stat().st_mtime_ns, previous)
            mcp = info["mcp"]
            self.assertEqual(mcp["args"], ["factory", "mcp", "--name", "forge"])
            self.assertEqual(mcp["register"][client][-5:], [mcp["command"], *mcp["args"]])
            self.assertEqual(Path(mcp["command"]).resolve(), Path(BIN).resolve())
            target.write_text("Private edits")
            refused = self.cli(*args, ok=False)
            self.assertNotIn("Private edits", refused)
            self.assertEqual(json.loads(refused)["reason"], "skill_install_refused")
            self.assertEqual(target.read_text(), "Private edits")
        self.assertFalse(self.state.exists())

    def test_link_and_scope_refusal(self):
        self.cli("agent", "--install", ok=False)
        self.cli("mcp", ok=False)
        for name in ("../test", "--remote", "forge\n", "forge-"):
            self.cli("mcp", "--name", name, ok=False)
        destination = self.home / "untouched"
        destination.mkdir()
        (self.home / ".agents").symlink_to(destination)
        self.cli("agent", "--client", "codex", "--install", ok=False)
        self.assertFalse(list(destination.iterdir()))
        target = self.home / ".claude/skills/millwright-operator/SKILL.md"
        target.parent.mkdir(parents=True)
        private = destination / "private"
        private.write_text("personal")
        target.symlink_to(private)
        self.cli("agent", "--client", "claude", "--install", ok=False)
        target.unlink()
        os.link(private, target)
        self.cli("agent", "--client", "claude", "--install", ok=False)
        self.assertEqual(private.read_text(), "personal")

    def exchange(self, calls=(), remote=False):
        events = [dict(id=1, method="initialize", params=dict(protocolVersion="2025-06-18", capabilities={},
                                                              clientInfo=dict(name="test", version="1"))),
                  dict(method="notifications/initialized"), dict(id=2, method="tools/list")]
        for i, (tool, args) in enumerate(calls, 3):
            events.append(dict(id=i, method="tools/call", params=dict(name=tool, arguments=args)))
        stdin = "".join(json.dumps(dict(jsonrpc="2.0", **event)) + "\n" for event in events)
        out = self.cli("mcp", "--name", "forge", *(["--remote"] if remote else []), data=stdin)
        self.assertNotIn("sensitive", out)
        self.assertNotIn(str(self.home), out)
        replies = [json.loads(line) for line in out.splitlines()]
        self.assertEqual(len(replies), len(calls) + 2)
        tools = replies[1]["result"]["tools"]
        self.assertTrue(all(t["annotations"]["readOnlyHint"] and not t["inputSchema"]["properties"]
                            and not t["inputSchema"]["additionalProperties"] for t in tools))
        expected = {"factory_plan", "factory_needs"} | ({"factory_status"} if remote else set())
        self.assertEqual({t["name"] for t in tools}, expected)
        return replies[2:]

    def test_mcp_closed_by_default(self):
        replies = self.exchange([("factory_status", {}), ("deploy", {}), ("factory_needs", {"name": "other"}),
                                 ("factory_plan", {"path": "sensitive"}), ("factory_needs", {})])
        self.assertTrue(all(r["error"]["code"] == -32602 for r in replies[:2]))
        self.assertTrue(all(r["result"]["isError"] for r in replies[2:]))
        config = json.loads(self.cli("agent", "--name", "forge", "--remote"))["result"]["mcp"]
        self.assertEqual(config["args"][-1], "--remote")
        self.assertTrue(self.exchange([("factory_status", {})], remote=True)[0]["result"]["isError"])
        self.assertFalse(self.state.exists())

    def test_private_cached_views(self):
        self.state = self.home / "custom operator"
        self.env["MW_OPERATOR_HOME"] = str(self.state)
        config = self.home / "example.json"
        config.write_text(json.dumps(json.loads(self.cli("example", "ssh"))["result"]))
        config.chmod(0o600)
        self.cli("init", "forge", "--config", str(config))
        folder = self.state / "forge"
        plan = dict(provider="ssh", name="forge", slots=2, agents=["sensitive"], rex=False, tailscale=True,
                    resources=["sensitive"], permissions=["sensitive"], plan_sha256="2" * 64,
                    estimate=dict(scope="sensitive", monthly_usd=None), key="sensitive", path=str(self.home))
        status = dict(provider="ssh", name="forge", state="partial", autonomous=False, observed=1700000000,
                      personal_id="sensitive", checks=[
                          dict(id="worker", state="blocked", owner="human", reason="sensitive", next="sensitive"),
                          dict(id="sensitive", state="unknown", owner="agent", next=str(self.home))])
        for name, data in (("plan", plan), ("status", status)):
            path = folder / (name + ".json")
            path.write_text(json.dumps(data))
            path.chmod(0o600)
        def files():
            return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.rglob("*") if p.is_file()}
        before = files()
        calls = [("factory_plan", {}), ("factory_needs", {})]
        a, b = self.exchange(calls)
        for reply in (a, b):
            self.assertFalse(reply["result"]["isError"], reply)
            self.assertTrue(reply["result"]["structuredContent"]["cached"])
        summary = a["result"]["structuredContent"]
        self.assertEqual(summary["plan_sha256"], plan["plan_sha256"])
        self.assertIsNone(summary["estimated_monthly_usd"])
        self.assertEqual(summary["permissions_count"], 1)
        needs = b["result"]["structuredContent"]
        self.assertEqual(needs["observed"], status["observed"])
        self.assertEqual([r["id"] for r in needs["checks"]], ["worker", "other"])
        self.assertEqual(files(), before)
        (folder / "plan.json").write_text(json.dumps(dict(plan, name="other")))
        (folder / "status.json").write_text(json.dumps(dict(status, state="sensitive")))
        self.assertTrue(all(r["result"]["isError"] for r in self.exchange(calls)))
        (folder / "plan.json").unlink()
        config.write_text(json.dumps(plan))
        (folder / "plan.json").symlink_to(config)
        self.assertTrue(self.exchange([("factory_plan", {})])[0]["result"]["isError"])
