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

    def test_only_the_rights_to_the_code_connect_a_project_again_that_lives_here_alone(self):
        import upstream

        app = self.authorize()

        def after(**changes):
            github_app.bind(self.c, dict(app, **changes))
            return upstream.connected(self.c, "shop")
        self.assertEqual(after(actions=["sync"]), {"web"})  # It may do less, and lives on GitHub as before.
        self.c.call("git.disconnect", dict(id="source", expected=self.c.need("git_remote", "source")["rev"]))
        self.assertEqual(upstream.connected(self.c, "shop"), set())
        self.assertEqual([after(actions=["sync"]), after(enabled=False), after()], [set(), set(), {"web"}])
        self.assertNotIn("ended", self.c.need("git_remote", "source"))

    def test_a_query_only_reads_with_the_access_of_its_own_repository(self):
        app = self.authorize()
        self.response.read.return_value = b'{"data":{}}'
        reads = dict(checks="read", contents="read")
        self.assertEqual(github_app.graphql(self.c, app, "query($a:Int){x}", dict(a=1), reads), dict(data={}))
        sent = self.provider.return_value.request.call_args
        self.assertEqual((sent.args, json.loads(sent.kwargs["body"])),
                         (("POST", "/graphql"), dict(query="query($a:Int){x}", variables=dict(a=1))))
        self.assertEqual(self.grant.call_args.args[1]["permissions"], reads)
        for query, wanted in (("mutation($a:Int){x}", reads), ("query($a:Int){x}", dict(contents="write")),
                              ("query($a:Int){x}", {})):
            with self.assertRaisesRegex(Error, "github_read_only"):
                github_app.graphql(self.c, app, query, {}, wanted)
        # The binding did not grant this, whatever the query needs.
        with self.assertRaisesRegex(Error, "github_permissions"):
            github_app.graphql(self.c, app, "query($a:Int){x}", {}, dict(actions="read"))

    def test_asking_too_often_is_not_a_lost_right(self):
        app, c = self.authorize(), self.c
        for status, headers, code in ((403, {}, "http_403"), (403, {"body": b'{"message": "You have exceeded a secondary rate limit."}'}, "http_429"), (403, {"retry-after": "60"}, "http_429"), (403, {"x-ratelimit-remaining": "0"}, "http_429"),
                                      (403, {"x-ratelimit-remaining": "12"}, "http_403"), (404, {"x-ratelimit-remaining": "0"}, "http_404"), (429, {}, "http_429")):
            self.response.status, self.response.getheader = status, headers.get
            self.response.read.return_value = headers.get("body", b'{"message": "Resource not accessible by integration"}')
            with self.assertRaises(Error) as caught:
                github_app.api(c, app, "GET", "/branches/main", {"checks": "read"})
            self.assertEqual(caught.exception.code, code, (status, headers))

    def test_positive_results_are_an_explicit_binding_change(self):
        self.cfg["required_success"] = {"✅ Reviewed": 32}
        saved = self.authorize()
        old = saved["required_success"]
        self.assertEqual(old, self.cfg.pop("required_success"))
        keep = self.c.call("github.setup", self.cfg)
        self.assertEqual(keep["required_success"], old)
        reset = self.c.call("github.setup", dict(self.cfg, required_success={}))
        self.assertEqual(reset["previous_required_success"], old)
        self.assertNotEqual(reset["plan_sha256"], keep["plan_sha256"])
        with self.assertRaisesRegex(Error, "github_plan_changed"):
            self.c.call("github.setup", dict(self.cfg, approve=reset["plan_sha256"]))
        self.assertEqual(self.c.need("github_app", "source"), saved)
        for wrong in (None, [], {"": 3}, {"extra ": 4}, {"review": False}, {"review": 0}, {"review": "3"}):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(Error, "invalid_github_evidence"):
                self.c.call("github.setup", dict(self.cfg, required_success=wrong))

    def test_declare_required_job_steps(self):
        self.cfg.update(required_success={"tests": 29}, required_steps={"tests": ["Check output"]})
        plan = self.c.call("github.setup", self.cfg)
        self.assertFalse(self.provider.called or self.grant.called)
        self.assertEqual(plan["github"]["permissions"]["actions"], "read")
        narrow = dict(plan["github"]["permissions"])
        del narrow["actions"]
        with self.assertRaisesRegex(Error, "invalid_github_permissions"):
            self.c.call("github.setup", dict(self.cfg, installation_permissions=narrow))
        self.c.call("github.setup", dict(self.cfg, approve=plan["plan_sha256"]))
        self.assertEqual(self.grant.call_args.args[1]["permissions"], {"actions": "read"})
        with self.assertRaisesRegex(Error, "github_permissions"):
            github_app.token(self.c, self.c.need("github_app", "source"), {"actions": "write"})
        old = self.cfg.pop("required_steps")
        current, = self.c.call("github.inventory", dict(project="shop"))["bindings"]
        self.assertEqual(current["required_steps"], old)
        keep = self.c.call("github.setup", self.cfg)
        self.assertEqual(keep["required_steps"], old)
        reset = self.c.call("github.setup", dict(self.cfg, required_steps={}))
        self.assertEqual(reset["previous_required_steps"], old)
        self.assertNotIn("actions", reset["github"]["permissions"])
        self.assertNotEqual(reset["plan_sha256"], keep["plan_sha256"])
        off = self.c.call("github.setup", dict(self.cfg, actions=["sync", "fetch"]))
        self.assertEqual(off["required_steps"], old)
        self.assertNotIn("actions", off["github"]["permissions"])
        for bad in (None, [], {"extra": ["Step"]}, {"tests": True}, {"tests": [""]}, {"tests": []},
                    {"tests": ["Bad "]}, {"tests": ["duplicate", "duplicate"]}):
            with self.subTest(bad=bad), self.assertRaisesRegex(Error, "invalid_github_evidence"):
                self.c.call("github.setup", dict(self.cfg, required_steps=bad))

    def test_attempt_observation_is_a_separate_read_grant(self):
        self.cfg.pop("label")
        self.cfg.update(actions=["attempts"])
        plan = self.c.call("github.setup", self.cfg)
        self.assertFalse(self.provider.called or self.grant.called)
        self.assertEqual(plan["github"]["permissions"], dict(actions="read", contents="read"))
        self.assertNotIn("report_writer", plan)
        self.c.call("github.setup", dict(self.cfg, approve=plan["plan_sha256"]))
        self.assertEqual(self.grant.call_args.args[1]["permissions"], {"actions": "read"})
        self.assertFalse(self.c.all("route") or self.c.all("git_remote"))
        app = self.c.need("github_app", "source")
        for key, value in (("issues", "read"), ("actions", "write"), ("contents", "write")):
            with self.assertRaisesRegex(Error, "github_permissions"):
                github_app.token(self.c, app, {key: value})
        for op in ("github.checks", "github.report", "github.merge"):
            with self.assertRaisesRegex(Error, "denied"):
                self.c.call(op, dict(id="source", number=1))
        self.provider.assert_called_once_with("api.github.com", timeout=20)

    def test_inventory_uses_the_binding_without_requesting_access(self):
        self.cfg.update(actions=["fetch", "sync", "checks"], installation_permissions=dict(
            contents="write", issues="write", pull_requests="write", checks="read", statuses="read", actions="read"))
        app = self.authorize()
        self.grant.reset_mock()
        self.provider.reset_mock()
        self.path.unlink()
        c = self.c
        before = c.db.total_changes
        binding, = c.call("github.inventory", dict(project="shop"))["bindings"]
        self.assertEqual(c.db.total_changes, before)
        self.assertEqual(binding["permissions"], dict(contents="read", issues="read", pull_requests="read",
                                                      checks="read", statuses="read"))
        self.assertEqual(binding["revision"], app["rev"])
        for hidden in (self.secret, str(self.path), "installation_permissions", "installation_id", "gateway"):
            self.assertNotIn(hidden, json.dumps(binding))
        self.assertEqual(c.need("github_app", "source"), app)
        # A different project cannot discover the binding.
        c.call("project.create", dict(id="other"))
        self.assertEqual(c.call("github.inventory", dict(project="other"))["bindings"], [])
        with self.assertRaisesRegex(Error, "github_permissions"):
            github_app.token(c, app, dict(contents="write"))
        self.grant.assert_not_called()
        self.provider.assert_not_called()

    def test_inventory_separates_publication_from_other_permissions(self):
        app = self.authorize()
        c = self.c
        self.grant.reset_mock()
        self.provider.reset_mock()
        binding, = c.call("github.inventory", dict(project="shop"))["bindings"]
        self.assertIn("publish", binding["actions"])
        self.assertEqual(binding["permissions"]["contents"], "write")
        self.assertNotIn("workflows", binding["permissions"])
        with self.assertRaisesRegex(Error, "github_permissions"):
            github_app.token(c, app, {"workflows": "write"})
        proposal = c.call("github.disable", dict(id="source"))
        c.call("github.disable", dict(id="source", approve=proposal["plan_sha256"]))
        off, = c.call("github.inventory", dict(project="shop"))["bindings"]
        self.assertFalse(off["enabled"])
        self.assertEqual(off["permissions"], {})
        self.assertGreater(off["revision"], binding["revision"])
        self.grant.assert_not_called()
        self.provider.assert_not_called()

    def test_the_right_for_pipeline_files_is_asked_for_only_where_a_push_needs_it(self):
        with self.assertRaisesRegex(Error, "invalid_github_actions"):
            self.c.call("github.setup", dict(self.cfg, actions=["fetch", "pipeline"]))
        self.cfg["actions"] = [*self.cfg["actions"], "pipeline"]
        self.assertEqual(self.c.call("github.setup", self.cfg)["github"]["permissions"]["workflows"], "write")
        self.authorize()
        r = self.c.need("git_remote", "source")
        with patch.object(publication.subprocess, "run") as run:
            run.return_value.returncode, run.return_value.stdout = 0, b""
            for more, wanted in (({}, dict(contents="write")), (dict(rights=dict(workflows="write")), dict(contents="write", workflows="write"))):
                publication.invoke(self.c, r, "push", r["url"], **more)
                self.assertEqual(self.grant.call_args.args[1]["permissions"], wanted)

    def test_failed_sync_reports_scope_and_health_until_recovery(self):
        self.authorize()
        c = self.c
        args = dict(id="source", open_only=True)
        healthy = self.grant.return_value
        alert = ["sync_incomplete", "source"]
        self.assertNotIn(alert, c.call("health", {})["alerts"])
        self.grant.return_value = dict(ok=False, reason="gateway_github_policy_expiring")
        sync = c.call("integrations.sync", args)
        self.assertFalse(sync["complete"])
        self.assertTrue(sync["open_only"])
        self.assertEqual(sync["reason"], "github_policy_expiring")
        self.assertEqual(sync["failures"], 1)
        self.assertGreater(sync["retry"], sync["updated"])
        for key in ("count", "cursor", "excluded_closed"):
            self.assertNotIn(key, sync)
        self.assertIn(alert, c.call("health", {})["alerts"])
        self.assertEqual(c.call("integrations.status", {})[0]["health"], "incomplete")
        # Never reflect arbitrary responses into durable records.
        self.grant.return_value = dict(ok=False, reason=self.secret)
        failed = c.call("integrations.sync", dict(id="source"))
        self.assertFalse(failed["complete"])
        self.assertNotIn("open_only", failed)
        self.assertEqual(failed["reason"], "github_credential_unavailable")
        self.assertEqual(failed["failures"], 2)
        self.assertNotIn(self.secret, json.dumps(failed))
        self.grant.return_value = healthy
        self.response.read.return_value = b"[]"
        restored = c.call("integrations.sync", args)
        self.assertTrue(restored["complete"] and restored["open_only"])
        self.assertEqual(restored["failures"], 0)
        self.assertNotIn("reason", restored)
        self.assertNotIn("retry", restored)
        self.assertNotIn(alert, c.call("health", {})["alerts"])
        # Preserve visibility for old records without a scope. Retiring a route clears the alert.
        c.put("sync", "source", dict(complete=False, failures=1))
        self.assertIn(alert, c.call("health", {})["alerts"])
        off = c.call("github.disable", dict(id="source"))
        c.call("github.disable", dict(id="source", approve=off["plan_sha256"]))
        self.assertNotIn(alert, c.call("health", {})["alerts"])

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

    def test_make_existing_issue_binding_the_primary_tracker(self):
        import work
        self.authorize()
        c = self.c
        before = c.need("project", "shop")
        identity = c.need("github_app", "source")["github"]
        c.put("sync", "source", dict(complete=True))
        cfg = dict(self.cfg, hosted=True)
        plan = c.call("github.setup", cfg)
        self.assertTrue(plan["hosted"])
        self.assertEqual(plan["github"], identity)
        self.assertEqual(c.need("project", "shop"), before)
        with self.assertRaisesRegex(Error, "github_plan_changed"):
            c.call("github.setup", dict(self.cfg, approve=plan["plan_sha256"]))
        c.call("github.setup", dict(cfg, approve=plan["plan_sha256"]))
        self.assertEqual(c.need("project", "shop")["tracker"], "source")
        self.assertTrue(c.need("route", "source")["hosted"])
        intel = c.home / "intelligence"
        page = git(intel, "show", "HEAD:shop/project/shop.md").split("```json\n")[1].split("\n```")[0]
        self.assertEqual(json.loads(page), c.need("project", "shop"))
        self.assertFalse(c.need("sync", "source")["complete"])
        self.assertTrue(c.call("github.setup", self.cfg)["hosted"])
        self.assertTrue(c.call("github.inventory", dict(project="shop"))["bindings"][0]["hosted"])
        for change in (dict(hosted=False), dict(id="second")):
            with self.assertRaisesRegex(Error, "authority_conflict"):
                c.call("github.setup", dict(cfg, **change))
        self.response.read.return_value = json.dumps([dict(number=42, title="Item", state="open",
            body="request", labels=[{"name":"agent work"}], updated_at="2026-02-01T00:00:00Z")]).encode()
        c.call("integrations.sync", dict(id="source"))
        ticket, = c.all("ticket")
        self.assertFalse(ticket["authorized"])
        self.assertNotIn("tracker_incomplete", work.blockers(c, ticket, False))
        self.assertIn("tracker_incomplete", work.blockers(c, dict(ticket, external="other/42"), False))
        self.assertIn("tracker_incomplete", work.blockers(c, dict(ticket, id="LOCAL"), False))
        remove = c.call("github.disable", dict(id="source"))
        c.call("github.disable", dict(id="source", approve=remove["plan_sha256"]))
        self.assertEqual(c.need("project", "shop")["tracker"], "source")
        self.assertIn("tracker_incomplete", work.blockers(c, ticket, False))

    def page(self):
        text = git(self.c.home / "intelligence", "show", "HEAD:shop/project/shop.md")
        return json.loads(text.split("```json\n")[1].split("\n```")[0])

    def test_an_app_joins_the_lists_that_a_project_trusts_and_can_leave_again(self):
        c = self.c
        c.call("integrations.configure", dict(project="shop", id="other", provider="linear", origin="https://example.invalid",
                                              consent=True, hosted=True, target="team", actions=["sync"]))
        self.assertEqual(self.page(), c.need("project", "shop"))
        cfg = dict(self.cfg, hosted=True)
        plan = c.call("github.setup", cfg)
        self.assertEqual(plan["beside"], ["other"])
        c.call("github.setup", dict(cfg, approve=plan["plan_sha256"]))
        p = c.need("project", "shop")
        self.assertEqual((p["tracker"], p["trackers"]), ("other", ["source"]))
        self.assertEqual(self.page(), p)
        # A later setup that does not mention it keeps the choice, and changes nothing about the project.
        plan = c.call("github.setup", self.cfg)
        self.assertEqual((plan["hosted"], "beside" in plan, "leaves" in plan), (True, False, False))
        c.call("github.setup", dict(self.cfg, approve=plan["plan_sha256"]))
        self.assertEqual(c.need("project", "shop"), p)
        # Turned off, it stays on the list: its tickets wait.
        remove = c.call("github.disable", dict(id="source"))
        c.call("github.disable", dict(id="source", approve=remove["plan_sha256"]))
        self.assertEqual(c.need("project", "shop"), p)
        cfg = dict(self.cfg, hosted=False)
        plan = c.call("github.setup", cfg)
        self.assertEqual(plan["leaves"], ["other"])
        c.call("github.setup", dict(cfg, approve=plan["plan_sha256"]))
        p = c.need("project", "shop")
        self.assertEqual((p["tracker"], "trackers" in p, c.need("route", "source")["hosted"]), ("other", False, False))
        self.assertEqual(self.page(), p)

    def test_an_app_that_was_only_switched_off_goes_on_where_it_was(self):
        c, routes = self.c, lambda: self.c.need("ticket_start", "shop")["routes"]
        def setup(**fields):
            cfg = dict(self.cfg, **fields)
            c.call("github.setup", dict(cfg, approve=c.call("github.setup", cfg)["plan_sha256"]))
        c.call("integrations.configure", dict(project="shop", id="other", provider="linear", origin="https://example.invalid",
                                              consent=True, hosted=True, target="team", actions=["sync"]))
        setup(hosted=True)
        c.put("ticket_start", "shop", dict(project="shop", routes=dict(source=5, other=6)))
        c.call("github.disable", dict(id="source", approve=c.call("github.disable", dict(id="source"))["plan_sha256"]))
        setup()
        self.assertEqual(routes(), dict(source=5, other=6))
        # Taken out and back in is a new beginning, and only for this list.
        setup(hosted=False)
        setup(hosted=True)
        self.assertEqual(routes(), dict(other=6))

    def test_turning_an_app_off_never_puts_its_list_back(self):
        """An older version may have dropped it, because it knows one list only."""
        c = self.c
        cfg = dict(self.cfg, hosted=True)
        c.call("github.setup", dict(cfg, approve=c.call("github.setup", cfg)["plan_sha256"]))
        p = c.need("project", "shop")
        self.assertEqual(p["tracker"], "source")
        p = c.put("project", "shop", dict(p, tracker="other"))
        c.call("github.disable", dict(id="source", approve=c.call("github.disable", dict(id="source"))["plan_sha256"]))
        self.assertEqual(c.need("project", "shop"), p)

    def test_a_page_from_before_the_lists_were_kept_on_it_does_not_block_another_list(self):
        c = self.c
        p = c.need("project", "shop")
        c.put("project", "shop", dict(p, tracker="other"))  # As an older version did, without the page.
        self.assertNotIn("tracker", self.page())
        cfg = dict(self.cfg, hosted=True)
        c.call("github.setup", dict(cfg, approve=c.call("github.setup", cfg)["plan_sha256"]))
        self.assertEqual(self.page(), c.need("project", "shop"))
        self.assertEqual(c.need("project", "shop")["trackers"], ["source"])
        page = c.home / "intelligence/shop/project/shop.md"
        page.write_text("Unfinished notes\n")
        c.call("integrations.configure", dict(project="shop", id="third", provider="linear", origin="https://example.invalid",
                                              consent=True, hosted=True, target="team", actions=["sync"]))
        self.assertEqual((page.read_text(), c.need("project", "shop")["trackers"]), ("Unfinished notes\n", ["source", "third"]))

    def test_pinned_release_requires_current_primary_app(self):
        import work

        self.cfg["hosted"] = True
        self.authorize()
        c = self.c
        p = c.need("project", "shop")
        pins = dict(web=git(p["mirrors"]["web"], "rev-parse", "refs/heads/main"))
        t = c.call("release.request", dict(project="shop", expected=p["rev"], pins=pins, authorized=True))
        self.assertIn("tracker_incomplete", work.blockers(c, t))
        self.response.read.return_value = b"[]"
        sync = c.call("integrations.sync", dict(id="source", open_only=True))
        self.assertTrue(sync["complete"])
        self.assertNotIn("tracker_incomplete", work.blockers(c, t))
        self.assertIn("controller_release", work.blockers(c, t, admit=False, worker="remote"))
        for offset in (-1, 301):
            with patch.object(work, "now", return_value=sync["updated"] + offset):
                self.assertIn("tracker_incomplete", work.blockers(c, t))
        c.put("sync", "source", dict(complete=False))
        self.assertIn("tracker_incomplete", work.blockers(c, t))
        c.call("integrations.sync", dict(id="source"))
        remove = c.call("github.disable", dict(id="source"))
        c.call("github.disable", dict(id="source", approve=remove["plan_sha256"]))
        self.assertIn("tracker_incomplete", work.blockers(c, t))

    def test_primary_binding_preserves_pending_project_edits(self):
        cfg = dict(self.cfg, hosted=True)
        approval = self.c.call("github.setup", cfg)["plan_sha256"]
        page = self.c.home / "intelligence/shop/project/shop.md"
        page.write_text("Unfinished notes\n")
        with self.assertRaisesRegex(Error, "unverified_manifest"):
            self.c.call("github.setup", dict(cfg, approve=approval))
        self.assertEqual(page.read_text(), "Unfinished notes\n")
        self.assertNotIn("tracker", self.c.need("project", "shop"))

    def test_hosted_app_requires_sync_and_a_boolean(self):
        for cfg in (dict(self.cfg, hosted="yes"), dict(self.cfg, hosted=1),
                    dict(self.cfg, hosted=True, actions=["fetch"])):
            with self.assertRaisesRegex(Error, "invalid_hosted_tracker"):
                self.c.call("github.setup", cfg)
        self.assertFalse(self.provider.called)
        self.assertNotIn("tracker", self.c.need("project", "shop"))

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
        binding, = c.call("github.inventory", dict(project="shop"))["bindings"]
        self.assertFalse(binding["last_probe"])
        self.assertEqual(binding["permissions"]["contents"], "write")
        proposal = c.call("github.disable", dict(id="source"))
        with self.assertRaises(Error):
            c.call("github.disable", dict(id="source", approve="bad"))
        c.call("github.disable", dict(id="source", approve=proposal["plan_sha256"]))
        self.assertFalse(c.need("github_app", "source")["enabled"])
        for op in ("integrations.sync", "git.fetch", "github.checks"):
            with self.assertRaises(Error):
                c.call(op, {"id":"source", "expected":2})
        self.assertEqual(self.provider.call_count, 2)

    def test_reports_require_separate_opt_in_with_no_edit_route(self):
        with self.assertRaisesRegex(Error, "invalid_github_actions"):
            self.c.call("github.setup", dict(self.cfg, actions=["reports"]))
        cfg = dict(self.cfg, actions=["reports", "sync"])
        plan = self.c.call("github.setup", cfg)
        self.assertEqual(plan["github"]["permissions"], {"issues": "write"})
        self.assertTrue(plan["report_writer"]["create"])
        self.assertFalse(self.c.all("report_writer"))
        self.assertFalse(self.grant.called or self.provider.called)
        self.c.call("github.setup", dict(cfg, approve=plan["plan_sha256"]))
        self.assertEqual(self.c.need("route", "source")["actions"], ["sync"])
        self.assertFalse(self.c.call("github.setup", cfg)["report_writer"]["create"])
        for op in ("github.issue", "github.comment"):
            with self.assertRaisesRegex(Error, "denied"):
                self.c.call(op, dict(id="source", number=9))
        args = dict(id="source", key="run-64", title="Build failure", body="Publish stopped")
        path = "/repos/Shop/web"
        rows = []
        def receiver(method, target, body, headers):
            self.assertEqual(headers["Authorization"], "Bearer " + self.secret)
            if method == "GET" and target.startswith((path + "/issues?state=all&", path + "/issues?state=open&")):
                result = rows
            elif method == "GET" and target.startswith(path + "/labels?"):
                result = [dict(id=47, name="agent work")]
            elif method == "GET" and target == path + "/issues/9":
                result, = rows
            else:
                self.assertEqual((method, target), ("POST", path + "/issues"))
                data = json.loads(body)
                self.assertEqual(data.pop("labels"), ["agent work"])
                result = dict(id=151, number=9, repository_url="https://api.github.com" + path,
                              labels=[dict(id=47, name="agent work")], state="open", user=dict(type="Bot"),
                              performed_via_github_app=dict(id=12), **data)
                rows.append(result)
            self.response.read.return_value = json.dumps(result).encode()
        self.provider.return_value.request.side_effect = receiver
        preview = self.c.call("github.report", args)
        self.assertEqual((preview["action"], rows), ("create", []))
        receipt = self.c.call("github.report", dict(args, approve=preview["plan_sha256"]))
        self.assertEqual(receipt["receipt"], dict(issue=151, number=9))
        self.assertEqual(self.grant.call_args.args[1]["permissions"], {"issues": "write"})
        self.assertEqual(len(rows), 1)
        revoke = self.c.call("github.disable", dict(id="source"))
        self.c.call("github.disable", dict(id="source", approve=revoke["plan_sha256"]))
        with self.assertRaisesRegex(Error, "denied"):
            self.c.call("github.report", args)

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
