"""GitHub App operator setup against a private controller and an offline SSH transcript."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from helper import BIN, ROOT, Factory
from test_control import git, repo

sys.path.insert(0, str(ROOT / "scripts"))
import factory
import factory_github as operator
from factory_common import Invalid, encode, example, save, sha


class FactoryGitHub(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.registry, self.home = self.root / "registry", self.root / "controller"
        self.config = self.root / "github.json"
        save(self.config, operator.EXAMPLE)
        self.env = dict(HOME=str(self.root), MW_OPERATOR_HOME=str(self.registry), MW_HOME=str(self.home))

    def cli(self, *args, error=None):
        p = subprocess.run([BIN, "factory", "github", *args], capture_output=True, timeout=20,
                           env=dict(os.environ, **self.env))
        self.assertNotIn(b"never-print-this", p.stdout + p.stderr)
        response = json.loads(p.stdout)
        self.assertEqual((p.returncode == 0, response["ok"]), (error is None, error is None), response)
        if error:
            self.assertEqual(response["reason"], error)
        return response.get("result")

    def test_offline_registration_uses_exact_actions(self):
        self.assertEqual(self.cli("--example"), operator.EXAMPLE)
        entry = self.cli("--manifest", self.config, "--organization", "Orchard")
        self.assertEqual(entry["permissions"], dict(contents="read", issues="read"))
        url = urlsplit(entry["registration_url"])
        self.assertEqual((url.scheme, url.netloc, url.path),
                         ("https", "github.com", "/organizations/Orchard/settings/apps/new"))
        settings = parse_qs(url.query)
        for key in ("public", "webhook_active", "request_oauth_on_install"):
            self.assertEqual(settings.pop(key), ["false"])
        self.assertNotIn("garden-web", url.query)
        self.assertEqual(set(settings), {"issues", "contents", "url"})
        save(self.config, dict(actions=["fetch", "publish", "sync", "issues", "checks", "merge"]))
        expanded = self.cli("--manifest", self.config)
        self.assertEqual(urlsplit(expanded["registration_url"]).path, "/settings/apps/new")
        self.assertEqual(expanded["permissions"], dict(contents="write", issues="write", pull_requests="write",
                                                       checks="read", statuses="read"))
        self.cli("--manifest", self.config, "--organization", "org/other", error="invalid_github_organization")
        self.cli("--example", "--approve", "a"*64, error="offline_github_options_only")
        for actions in (["merge"], ["admin"], ["issues"], ["publish"], []):
            save(self.config, dict(actions=actions))
            self.cli("--manifest", self.config, error="invalid_github_actions")
        self.assertFalse(self.registry.exists() or self.home.exists())

    def test_registration_names_step_access(self):
        item = dict(actions=["checks"], required_success={"Checks": 29}, required_steps={"Checks": ["Build"]})
        save(self.config, item)
        self.assertEqual(self.cli("--manifest", self.config)["permissions"]["actions"], "read")
        save(self.config, dict(item, required_success={}))
        self.cli("--manifest", self.config, error="invalid_github_evidence")

    def test_refuse_embedded_grants_or_secrets_before_transport(self):
        self.cli("--config", self.config, error="specify_local_or_factory")
        self.cli("--check", "web", "--local", "--approve", "a"*64, error="invalid_github_approval")
        self.cli("--disable", "web", "--local", error="existing_local_factory_required")
        self.cli("--disable", "web", "--factory", "other", error="unknown_factory")
        for field in ("token", "private_key", "approve", "target", "credential"):
            save(self.config, dict(operator.EXAMPLE, **{field: "never-print-this"}))
            self.cli("--config", self.config, "--factory", "forge", error="invalid_github_config")
        self.config.write_text('{"actions":["fetch"], "actions":["publish"]}')
        self.cli("--manifest", self.config, error="duplicate_field")
        self.assertFalse(self.home.exists())

    def test_local_preview_runs_on_existing_controller_only(self):
        ctl = Factory(self.home)
        src = self.root / "web"
        repo(src, {"README.md": "private fixture\n"})
        url = "https://github.com/Orchard/web.git"
        git(src, "remote", "add", "origin", url)
        spec = dict(id=421, url=url, repo="Orchard/web", private=True, branch="main",
                    commit=git(src, "rev-parse", "HEAD"))
        ctl("project.adopt", id="garden", repos={"web": str(src)},
            dependencies=dict(schema=1, sources=dict(web=spec), relationships={}))
        save(self.config, dict(operator.EXAMPLE, gateway=str(self.root / "pending" / "client.json")))
        plan = self.cli("--local", "--config", self.config)
        self.assertIsNone(plan["identity"])
        self.cli("--local", "--config", self.config, "--approve", plan["plan_sha256"], error="github_plan_changed")
        self.assertEqual(plan["github"]["repository_id"], spec["id"])
        self.assertEqual(plan["github"]["repository"], spec["repo"])
        self.assertEqual(plan["github"]["permissions"], dict(contents="read", issues="read"))
        self.assertEqual(plan["plan_sha256"], self.cli("--local", "--config", self.config)["plan_sha256"])
        config = json.loads(self.config.read_text())
        save(self.config, dict(config, required_success={"Independent review": 71}))
        strict = self.cli("--local", "--config", self.config)
        self.assertEqual(strict["github"], plan["github"])
        self.assertEqual(strict["required_success"], {"Independent review": 71})
        self.assertNotEqual(strict["plan_sha256"], plan["plan_sha256"])
        save(self.config, dict(config, required_success={"Independent review": 0}))
        self.cli("--local", "--config", self.config, error="invalid_github_evidence")
        save(self.config, dict(config, hosted=True))
        primary = self.cli("--local", "--config", self.config)
        self.assertTrue(primary["hosted"])
        self.assertNotEqual(primary["plan_sha256"], plan["plan_sha256"])
        self.assertEqual(primary["github"], plan["github"])
        self.assertNotIn("tracker", ctl("record", kind="project", id="garden"))
        shared = dict(contents="write", issues="write", pull_requests="write", checks="read", statuses="read")
        save(self.config, dict(config, installation_permissions=shared))
        reader = self.cli("--local", "--config", self.config)
        self.assertEqual(reader["github"], dict(plan["github"], installation_permissions=shared))
        self.assertNotEqual(reader["plan_sha256"], plan["plan_sha256"])
        self.assertEqual(self.cli("--manifest", self.config)["permissions"], plan["github"]["permissions"])
        for invalid in (dict(contents="read"), dict(shared, administration="read"), None):
            save(self.config, dict(config, installation_permissions=invalid))
            self.cli("--local", "--config", self.config, error="invalid_github_permissions")
        save(self.config, dict(config, hosted="true"))
        self.cli("--local", "--config", self.config, error="invalid_hosted_tracker")
        for kind in ("github_app", "git_remote", "route", "ticket"):
            self.assertEqual(ctl("list", kind=kind), [])
        self.assertFalse(self.registry.exists())

    def test_remote_controller_is_pinned_and_approval_replays(self):
        path = self.registry / "forge"
        path.mkdir(mode=0o700, parents=True)
        self.registry.chmod(0o700)
        controller = "c"*32
        config = example("aws")
        save(path / "factory.json", config)
        save(path / "deployment.json", dict(name="forge", controller=controller, config=sha(encode(config))))
        save(path / "login.ssh", {})
        packets = []
        changed = False

        def reply(command, **kw):
            self.assertNotIn("GITHUB_TOKEN", kw["env"])
            self.assertIn("-oStrictHostKeyChecking=yes", command)
            self.assertIn("-oForwardAgent=no", command)
            self.assertEqual(command[-2], "forge")
            self.assertEqual(shlex.split(command[-1]),
                             ["env", "MW_HOME=/srv/millwright/home", "/usr/local/bin/millwright", "rpc"])
            packet = json.loads(kw["input"])
            self.assertEqual(packet["target"], controller)
            packets.append(packet)
            body = dict(schema=1, ok=True, instance="d"*32 if changed else controller, target=packet["op"],
                        request=packet.get("request"), result={"id": packet["args"]["id"]})
            return subprocess.CompletedProcess(command, 0, encode(body), b"never-print-this")

        def invoke(*args):
            with patch.object(sys, "argv", ["factory.py", "github", "--factory", "forge", *args]):
                return factory.handle(factory.parse())

        with patch.dict(os.environ, dict(self.env, GITHUB_TOKEN="never-print-this")), \
                patch.object(operator.subprocess, "run", side_effect=reply):
            for _ in range(2):
                self.assertEqual(invoke("--config", str(self.config), "--approve", "a"*64), {"id": "garden-web"})
            self.assertEqual(packets[0], packets[1])
            self.assertIn("request", packets[0])
            self.assertEqual(packets[0]["args"], dict(operator.EXAMPLE, approve="a"*64))
            invoke("--disable", "garden-web")
            invoke("--check", "garden-web")
            self.assertEqual([p["op"] for p in packets[2:]], ["github.disable", "github.status"])
            changed = True
            with self.assertRaisesRegex(Invalid, "unconfirmed_controller"):
                invoke("--check", "garden-web")
            save(path / "factory.json", dict(config, slots=2))
            with self.assertRaisesRegex(Invalid, "run_factory_status"):
                invoke("--check", "garden-web")
        self.assertFalse(self.home.exists())
