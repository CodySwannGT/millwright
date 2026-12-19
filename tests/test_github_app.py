"""Run the real controller's GitHub bindings against recorded provider protocol shapes."""
import json
from pathlib import Path
import secrets
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT
from test_control import git, repo

sys.path[:0] = [str(ROOT / "engine"), str(ROOT / "scripts")]
import gateway_remote
import github_app
import publication
import readiness_operations
from core import Context, Error, now
from factory_common import save


class AppBinding(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.c = c = Context(self.root / "controller", "bind", True)
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        src = self.root / "source"
        repo(src, {"readme": "baseline\n"})
        self.url = "https://github.com/Shop/web.git"
        git(src, "remote", "add", "origin", self.url)
        spec = dict(id=1234, url=self.url, repo="Shop/web", private=True, branch="main",
                    commit=git(src, "rev-parse", "HEAD"))
        c.call("project.adopt", dict(id="shop", repos={"web": str(src)},
               dependencies=dict(schema=1, sources=dict(web=spec), relationships={})))
        client = self.root / "credentials"
        client.mkdir(mode=0o700)
        self.path = client / "client.json"
        save(self.path, dict(kind="mtls", address="127.0.0.1", port=8443, certificate="pin", subject="operator"))
        save(client / "client.pem", b"public cert")
        self.cfg = dict(id="source", project="shop", repo="web", app_id=12, installation_id=34,
                        operation="git", gateway=str(self.path), label="agent work",
                        actions=["fetch", "sync", "issues", "publish", "checks"])
        self.secret = secrets.token_urlsafe(100)
        self.grant = self.enterContext(patch.object(gateway_remote, "exchange", return_value=dict(
            ok=True, result=dict(token=self.secret, expires=now()+3580))))
        self.provider = self.enterContext(patch.object(github_app.http.client, "HTTPSConnection"))
        self.response = self.provider.return_value.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = json.dumps(dict(
            id=1234, full_name="Shop/web", default_branch="main", has_issues=True)).encode()

    def authorize(self):
        plan = self.c.call("github.setup", self.cfg)
        self.assertFalse(self.provider.called or self.grant.called)
        self.assertEqual(self.c.all("route"), [])
        self.assertTrue(self.c.call("github.setup", dict(self.cfg, approve=plan["plan_sha256"]))["available"])
        self.assertEqual(self.grant.call_args.args[0], self.path)
        self.assertEqual(self.grant.call_args.args[1], dict(op="github-token", operation="git",
                         project="shop", instance=self.c.instance, github=plan["github"], permissions={"checks": "read"}))
        self.provider.assert_called_once_with("api.github.com", timeout=20)
        return self.c.need("github_app", "source")

    def test_setup_and_intake(self):
        app = self.authorize()
        c = self.c
        self.assertNotIn("merge", app["actions"])
        self.assertNotIn("tracker", c.need("project", "shop"))
        self.assertEqual(c.all("grant"), [])
        self.response.read.return_value = json.dumps([
            dict(number=42, title="Product feedback", state="open", body="Some private details", labels=[{"name":"agent work"}],
                 updated_at="2026-02-01T00:00:00Z"), dict(pull_request={})]).encode()
        for _ in range(2):
            self.assertEqual(c.call("integrations.sync", dict(id="source"))["count"], 1)
        self.assertTrue(self.provider.return_value.request.call_args.args[1].endswith("&labels=agent%20work"))
        self.assertEqual(self.grant.call_count, 2)
        self.assertEqual(self.grant.call_args.args[1]["permissions"], {"issues": "read"})
        (ticket,) = c.all("ticket")
        self.assertEqual(ticket["external"], "source/42")
        self.assertFalse(ticket["authorized"])
        read = readiness_operations.integration(c, c.need("project", "shop"), "source", "sync")[0]
        self.assertEqual(read["state"], "ready")
        self.response.read.return_value = b'{"id":43,"number":7}'
        send = dict(route="source", action="issue", key="new", body=dict(title="New proposal"))
        self.assertEqual(c.call("integrations.send", send)["state"], "delivered")
        self.assertEqual(self.grant.call_args.args[1]["permissions"], {"issues": "write"})
        self.assertEqual(json.loads(self.provider.return_value.request.call_args.kwargs["body"])["labels"], ["agent work"])
        self.assertEqual(c.call("integrations.send", send)["state"], "delivered")
        self.assertEqual(self.grant.call_count, 3)
        data = " ".join(row[0] for row in c.db.execute("select data from events"))
        self.assertNotIn(self.secret, data)
        self.assertNotIn("Some private details", data)

    def test_fail_closed_and_disconnect(self):
        self.authorize()
        c = self.c
        for op, args in [("integrations.configure", dict(id="source", project="shop", provider="github",
                                                        target="Shop/web", actions=["sync"])),
                         ("git.connect", dict(id="source")), ("github.merge", dict(id="source", number=1)),
                         ("integrations.send", dict(route="source", action="pr", key="unverified", body={}))]:
            with self.assertRaises(Error):
                c.call(op, args)
        self.response.status = 302
        self.assertFalse(c.call("github.status", {"id":"source"})["available"])
        status = readiness_operations.integration(c, c.need("project", "shop"), "source", "sync")[0]
        self.assertEqual(status["reason"], "github_unavailable")
        proposal = c.call("github.disable", dict(id="source"))
        with self.assertRaises(Error):
            c.call("github.disable", dict(id="source", approve="bad"))
        c.call("github.disable", dict(id="source", approve=proposal["plan_sha256"]))
        self.assertFalse(c.need("github_app", "source")["enabled"])
        for op in ("integrations.sync", "git.fetch", "github.checks"):
            with self.assertRaises(Error):
                c.call(op, {"id":"source", "expected":2})
        self.assertEqual(self.provider.call_count, 2)

    def test_authority_and_identity(self):
        plan = self.c.call("github.setup", self.cfg)
        bad = dict(self.cfg, approve=plan["plan_sha256"])
        for change in [dict(installation_id=35), dict(actions=["fetch"]), dict(credential="other"),
                       dict(gateway=str(self.root/"source"/"remote.json")), dict(label="*")]:
            with self.assertRaises(Error):
                self.c.call("github.setup", dict(bad, **change))
        save(self.path.parent / "client.pem", b"replacement")
        with self.assertRaisesRegex(Error, "github_plan_changed"):
            self.c.call("github.setup", bad)
        self.c.role = "worker"
        with self.assertRaises(Error):
            self.c.call("github.setup", self.cfg)
        self.assertFalse(self.grant.called or self.provider.called)

    def test_fresh_scope_and_credential_boundaries(self):
        app = self.authorize()
        c = self.c
        with self.assertRaises(Error):
            github_app.token(c, app, dict(administration="write"))
        r = c.need("git_remote","source")
        with self.assertRaises(Error):
            publication.invoke(c, dict(r, url="https://example.com"), "ls-remote", self.url)
        with patch.object(publication.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b""
            for op, access in [("ls-remote","read"), ("push","write")]:
                publication.invoke(c, r, op, r["url"])
                self.assertEqual(self.grant.call_args.args[1]["permissions"], {"contents": access})
                self.assertNotIn(self.secret, str(run.call_args.args))
                env = run.call_args.kwargs["env"]
                self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
                self.assertEqual(env["GIT_TERMINAL_PROMPT"],"0")
        save(self.path.parent / "client.pem", b"replaced")
        with self.assertRaisesRegex(Error,"gateway_identity_changed"):
            github_app.token(c, app, dict(issues="read"))
        self.assertEqual(self.grant.call_count, 3)
