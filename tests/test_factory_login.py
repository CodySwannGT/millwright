"""Exercise CLI boundaries without signing in, using a network, or relying on real accounts."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from helper import BIN, ROOT, Factory

sys.path.insert(0, str(ROOT / "scripts"))
import factory_login as operator
import login_host as host
from factory_common import Invalid, encode, example, save, sha


class Login(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.registry = self.home / "operator"
        self.registry.mkdir(mode=0o700)
        self.c = dict(example("aws"), agents=["codex", "claude"])

    def register(self, name, controller):
        path = self.registry / name
        path.mkdir(mode=0o700)
        save(path / "factory.json", self.c)
        save(path / "deployment.json", dict(name=name, config=sha(encode(self.c)), controller=controller))
        return path

    def cli(self, *flags, error):
        p = subprocess.run([BIN, "login", *flags], capture_output=True, timeout=15,
                           env=dict(os.environ, HOME=str(self.home), MW_OPERATOR_HOME=str(self.registry),
                                    MW_HOME=str(self.home / "local")))
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(json.loads(p.stdout)["reason"], error)

    def test_choose_deployment_and_refuse_noninteractive_login(self):
        self.cli("--check", error="specify_factory")
        self.cli("--local", "--openai", error="existing_local_factory_required")
        self.register("forge", "a"*32)
        self.cli("--openai", error="private_terminal_required")
        self.cli("--anthropic", error="private_terminal_required")
        self.cli("--check", "--factory", "../forge", error="invalid_factory_name")
        self.cli("--check", "--ssh-config", self.home / "missing", error="unsafe_ssh_config")
        self.register("second", "b"*32)
        self.cli("--check", error="specify_factory")
        self.cli("--factory", "second", "--anthropic", error="private_terminal_required")
        self.assertFalse((self.home / "local").exists())

    def test_local_controller_and_remote_never_fall_through(self):
        f = Factory(self.home / "local")
        before = f("list", kind="profile")
        self.cli("--anthropic", error="private_terminal_required")
        path = self.register("forge", "b"*32)
        self.cli("--openai", error="specify_local_or_factory")
        self.cli("--local", "--openai", error="private_terminal_required")
        save(path / "factory.json", dict(self.c, agents=["codex"]))
        self.cli("--factory", "forge", "--check", error="run_factory_status")
        self.assertEqual(f("list", kind="profile"), before)

    def test_two_logins_are_independent_and_output_is_bounded(self):
        path = self.register("forge", "a"*32)
        args = SimpleNamespace(agent=None, check=True, ssh_config=None)
        commands = []

        def reply(cmd, **kw):
            self.assertIn("-T", cmd)
            self.assertIn("-oStrictHostKeyChecking=yes", cmd)
            self.assertIn("-oForwardAgent=no", cmd)
            self.assertEqual(cmd[-2], "forge")
            mode, agent, controller, cli, home = shlex.split(cmd[-1])[-5:]
            self.assertEqual((mode, controller), ("check", "a"*32))
            commands.append(agent)
            volume = host.select_volume(agent, controller, [])
            return subprocess.CompletedProcess(cmd, 0, f"stored {volume}\n".encode(), b"private diagnostic")

        with patch.object(operator.subprocess, "run", side_effect=reply):
            both = operator.login(path, self.c, args)
            args.agent = "claude"
            one = operator.login(path, self.c, args)
        self.assertEqual(commands, ["codex", "claude", "claude"])
        self.assertNotIn("private", json.dumps(both))
        self.assertEqual(one["logins"], {"claude": both["logins"]["claude"]})
        self.assertEqual(len({x["volume"] for x in both["logins"].values()}), 2)
        with self.assertRaisesRegex(Invalid, "unexpected_login_result"):
            operator.observe("forge", "codex", lambda _: [sys.executable, "-c", "print('stored private')"], False)

    def test_pinned_clients_and_credential_types(self):
        self.assertEqual(host.CLIENTS["codex"][0], ["login", "--device-auth"])
        self.assertEqual(host.CLIENTS["claude"][0], ["auth", "login", "--claudeai"])
        self.assertEqual(host.state("codex", subprocess.CompletedProcess([], 0, b"", b"Logged in using ChatGPT\n")),
                         "stored")
        self.assertEqual(host.state("codex", subprocess.CompletedProcess([], 1, b"Not logged in", b"")), "missing")
        for method in ("claude.ai", "api_key", "oauth_token", "third_party"):
            result = subprocess.CompletedProcess([], 0, encode(dict(loggedIn=True, authMethod=method)), b"")
            if method == "claude.ai":
                self.assertEqual(host.state("claude", result), "stored")
            else:
                with self.assertRaises(SystemExit):
                    host.state("claude", result)
        for rc, output in ((0, b"Not logged in"), (1, b"Logged in using ChatGPT"), (0, b"Logged in using API key")):
            with self.assertRaises(SystemExit):
                host.state("codex", subprocess.CompletedProcess([], rc, output, b""))

    def test_controller_and_provider_binding(self):
        alpha = host.select_volume("codex", "a"*32, [])
        beta = host.select_volume("codex", "b"*32, [])
        self.assertNotEqual(alpha, beta)
        self.assertEqual(host.select_volume("codex", "a"*32, ["mw-forge-codex"]), "mw-forge-codex")
        for names in ([alpha, beta], ["mw-forge-claude"], ["mw-/,other-codex"]):
            with self.assertRaises(SystemExit):
                host.select_volume("codex", "a"*32, names)
        label = "io.millwright.codex.controller"
        info = dict(Driver="local", Options=None, Labels={label: "a"*32})
        host.verify_volume(info, label, "a"*32)
        for changes in (dict(Driver="remote"), dict(Options={"device": "/"}), dict(Labels={label: "b"*32}),
                        dict(Labels={"io.millwright.claude.controller": "a"*32})):
            with self.assertRaises(SystemExit):
                host.verify_volume(dict(info, **changes), label, "a"*32)
