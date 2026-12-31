"""The choice at ingestion determines GitHub selection, independently of execution rights."""

import base64
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import unittest

from helper import BIN, ROOT, Factory
import test_enroll
import test_github_app
import test_ops_controls
import test_signals

sys.path[:0] = [str(ROOT / "engine"), str(ROOT / "scripts")]
import factory_github
from core import Error
from factory_common import save, sha, encode, example


def terminal(env, answer, *args):
    # Keep stdout as the JSON channel even when the operator answers in a terminal.
    reader, writer = os.openpty()
    try:
        os.write(reader, answer.encode() + b"\n")
        r = subprocess.run([BIN, *args], env=env, stdin=writer, stderr=writer,
                           stdout=subprocess.PIPE, timeout=90)
        prompt = os.read(reader, 8192) if select.select([reader], [], [], 1)[0] else b""
        return json.loads(r.stdout), prompt
    finally:
        os.close(reader)
        os.close(writer)


class IssueOwnership(unittest.TestCase):
    def fixture(self, cls):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def test_interactive_enrollment_and_replay(self):
        e = self.fixture(test_enroll.Enroll)
        args = ("enroll", str(e.src), "--local")
        default = e.command(e.src)
        self.assertEqual(default["plan"]["issue_ownership"], "factory")
        for answer, choice in [("", "factory"), ("no", "shared")]:
            preview, prompt = terminal(e.env, answer, *args)
            self.assertIn(b"Should the factory own issue triage for web?", prompt)
            self.assertEqual(preview["result"]["plan"]["issue_ownership"], choice)
        plan = preview["result"]
        self.assertEqual(e.command(e.src, "--issue-ownership", "shared"), plan)
        self.assertNotEqual(plan["plan_sha256"], default["plan_sha256"])
        approve = ("--approve", plan["plan_sha256"])
        self.assertEqual(e.command(e.src, *approve, "--issue-ownership", "factory", fail=True), "approval_mismatch")
        self.assertFalse(e.home.exists())
        receipt, prompt = terminal(e.env, "yes", *args, *approve)
        self.assertNotIn(b"triage", prompt)
        self.assertEqual(receipt["result"]["issue_ownership"], "shared")
        self.assertFalse(receipt["result"]["autonomous"])
        self.assertEqual(e.command(e.src, "--check"), receipt["result"])
        self.assertEqual(e.command(e.src, *approve), dict(receipt["result"], replayed=True))
        self.assertEqual(e.command(e.src, "--issue-ownership", "factory", fail=True), "ownership_mismatch")
        preview, prompt = terminal(e.env, "yes", *args)
        self.assertNotIn(b"triage", prompt)
        self.assertEqual(preview["result"]["plan"]["issue_ownership"], "shared")
        manifest = e.home / "intelligence" / receipt["result"]["manifest"]
        self.assertEqual(json.loads(manifest.read_text().split("```json\n")[1].split("\n```")[0])["issue_ownership"], "shared")

    def test_brownfield_answer_and_host_adoption(self):
        e = self.fixture(test_enroll.Enroll)
        bad, _ = terminal(e.env, "maybe", "enroll", str(e.src), "--local")
        self.assertEqual(bad["reason"], "answer_yes_or_no")
        self.assertFalse(e.home.exists())
        reg = Path(e.env["MW_OPERATOR_HOME"]) / "forge"
        reg.mkdir(mode=0o700, parents=True)
        reg.parent.chmod(0o700)
        config = example("aws")
        save(reg / "factory.json", config)
        save(reg / "deployment.json", dict(name="forge", controller="c"*32, config=sha(encode(config))))
        path = e.root / "adoption.json"
        cfg = dict(id="web", repos={"app": str(e.src)})
        save(path, cfg)
        args = ("factory", "adopt", "forge", "--config", str(path))
        proposal, prompt = terminal(e.env, "n", *args)
        self.assertIn(b"issue triage", prompt)
        self.assertEqual(proposal["result"]["project"], dict(cfg, issue_ownership="shared"))
        placement = proposal["result"]["placement"]
        self.assertEqual((placement["suggestion"], placement["already_here"]), ("ask", []))
        save(reg / "status.json", dict(checks=[
            dict(id="host", reason="observed"), dict(id="project", reason="no_projects"),
            dict(id="project", reason="observed", project="portal"), dict(id="project", reason="observed", project="web"),
            dict(id="project", reason="project_missing", project="planned")]))
        again, _ = terminal(e.env, "n", *args)
        self.assertEqual(again["result"]["placement"]["already_here"], ["portal"])
        self.assertIn("see everything in web?", again["result"]["placement"]["question"])
        # Who is already here is advice, so a newer status does not void a reviewed plan.
        self.assertEqual(again["result"]["plan_sha256"], proposal["result"]["plan_sha256"])
        save(path, dict(cfg, issue_ownership="factory"))
        refusal, prompt = terminal(e.env, "n", *args, "--approve", proposal["result"]["plan_sha256"])
        self.assertNotIn(b"issue triage", prompt)
        self.assertEqual(refusal["reason"], "approval_mismatch")
        ctl = Factory(e.home)
        adoption, prompt = terminal(e.env, "no", "project", "adopt", json.dumps(cfg))
        self.assertIn(b"issue triage", prompt)
        self.assertTrue(adoption["ok"], adoption)
        self.assertEqual(ctl("record", kind="project", id="web")["issue_ownership"], "shared")
        self.assertEqual(ctl("list", kind="route"), [])

    def test_custom_host_adoption_persists_choice(self):
        e = self.fixture(test_enroll.Enroll)
        ctl = Factory(e.home)
        project = dict(id="garden", repos={"web": str(e.src)}, issue_ownership="shared")
        payload = dict(op="adopt-v2", instance=ctl("status")["instance"]["uuid"], project=project, approval="d"*64)
        command = [sys.executable, "-IB", ROOT / "scripts/factory_host.py", base64.b64encode(encode(payload)).decode()]
        for _ in range(2):
            result = json.loads(subprocess.check_output(command, env=e.env, timeout=60))
            self.assertEqual(result, dict(project="garden", mirrors=1, gaps=0, issue_ownership="shared"))
        self.assertEqual(ctl("record", kind="project", id="garden")["issue_ownership"], "shared")

    def test_lisa_plan_records_the_prompt_and_rejects_a_changed_answer(self):
        fx = self.fixture(test_ops_controls.ControlTests)
        initial = fx.plan("typescript")
        self.assertEqual(initial["issue_ownership"], "factory")
        args = ("project", "migrate", "--from", "lisa", str(fx.repo),
                "--controls", json.dumps({str(fx.repo): str(fx.file)}))
        result, prompt = terminal(dict(os.environ, MW_HOME=str(fx.f.home)), "n", *args)
        self.assertIn(b"issue triage", prompt)
        plan, = result["result"]
        self.assertEqual(plan["issue_ownership"], "shared")
        self.assertNotEqual(plan["id"], initial["id"])
        self.assertEqual(fx.f.fail("project.migrate", apply=plan["id"], issue_ownership="factory"),
                         "ownership_mismatch")
        self.assertFalse(fx.f("list", kind="project"))

    def test_project_defaults_shared_inheritance_and_disabled_sync(self):
        e = self.fixture(test_enroll.Enroll)
        ctl = Factory(e.home)
        ctl("project.create", id="new")
        self.assertEqual(ctl("record", kind="project", id="new")["issue_ownership"], "factory")
        self.assertEqual(ctl.fail("project.create", id="bad", issue_ownership="all"), "invalid_issue_ownership")
        source = dict(id=721, url="https://github.com/Orchard/web.git", repo="Orchard/web",
                      branch="main", commit=e.pin)
        ctl("project.adopt", id="garden", repos={"web": str(e.src)}, issue_ownership="shared",
            dependencies=dict(schema=1, sources=dict(web=source), relationships={}))
        cfg = dict(factory_github.EXAMPLE, gateway=str(e.root / "client.json"))
        self.assertNotIn("label", cfg)
        self.assertNotIn("issue_ownership", cfg)
        plan = ctl("github.setup", **cfg)
        self.assertEqual((plan["issue_ownership"], plan["label"]), ("shared", "millwright"))
        all_issues = ctl("github.setup", **cfg, issue_ownership="factory")
        self.assertIsNone(all_issues["label"])
        self.assertNotEqual(plan["plan_sha256"], all_issues["plan_sha256"])
        self.assertEqual(plan["github"]["permissions"], all_issues["github"]["permissions"])
        read = ctl("github.setup", **dict(cfg, actions=["fetch"]))
        self.assertNotIn("issue_ownership", read)
        self.assertNotIn("issues", read["github"]["permissions"])
        for extra in [dict(issue_ownership="factory", label="one"), dict(label=""),
                      dict(actions=["fetch"], issue_ownership="shared"), dict(issue_ownership=None)]:
            self.assertIn(ctl.fail("github.setup", **dict(cfg, **extra)),
                          ("invalid_issue_ownership", "invalid_github_label"))
        self.assertEqual(ctl("list", kind="route"), [])
        self.assertEqual(ctl("list", kind="ticket"), [])

    def test_factory_intake_includes_unlabeled_issues_without_grants(self):
        fx = self.fixture(test_github_app.AppBinding)
        del fx.cfg["label"]
        app = fx.authorize()
        self.assertEqual(app["issue_ownership"], "factory")
        self.assertIsNone(app["label"])
        c = fx.c
        fx.response.read.return_value = json.dumps([
            dict(number=1, title="Investigate", state="open", updated_at="2026-01-01", labels=[]),
            dict(number=2, title="Fixed", state="closed", updated_at="2026-01-02", labels=[dict(name="bug")]),
            dict(number=3, pull_request={})]).encode()
        for _ in range(2):
            self.assertEqual(c.call("integrations.sync", dict(id="source"))["count"], 2)
            self.assertNotIn("labels=", fx.provider.return_value.request.call_args.args[1])
        tickets = c.all("ticket")
        self.assertEqual({t["external"]: t["external_closed"] for t in tickets}, {"source/1": False, "source/2": True})
        self.assertFalse(any(t["authorized"] for t in tickets))
        self.assertEqual(c.all("grant"), [])
        self.assertEqual(c.all("attempt"), [])
        fx.response.read.return_value = b'{"id":4,"number":4}'
        c.call("integrations.send", dict(route="source", action="issue", key="new", body=dict(title="Proposal")))
        self.assertNotIn("labels", json.loads(fx.provider.return_value.request.call_args.kwargs["body"]))

    def test_legacy_filter_and_reviewed_change_keep_ticket_ids(self):
        fx = self.fixture(test_github_app.AppBinding)
        c = fx.c
        app = fx.authorize()
        app.pop("issue_ownership")
        c.put("github_app", "source", app)
        cfg = dict(fx.cfg)
        del cfg["label"]
        inherited = c.call("github.setup", cfg)
        self.assertEqual((inherited["issue_ownership"], inherited["label"]), ("shared", "agent work"))
        items = [dict(number=1, title="Request", state="open", updated_at="2026-01-01", labels=[]),
                 dict(number=2, title="Task", state="open", updated_at="2026-01-01", labels=[dict(name="AGENT WORK")])]
        fx.response.read.return_value = json.dumps(items).encode()
        self.assertEqual(c.call("integrations.sync", dict(id="source"))["count"], 1)
        ticket, = c.all("ticket")
        self.assertEqual(ticket["external"], "source/2")
        change = dict(cfg, issue_ownership="factory")
        plan = c.call("github.setup", change)
        self.assertEqual(plan["previous_intake"], dict(issue_ownership="shared", label="agent work"))
        with self.assertRaisesRegex(Error, "github_plan_changed"):
            c.call("github.setup", dict(change, approve=inherited["plan_sha256"]))
        self.assertEqual(c.need("route", "source")["label"], "agent work")
        fx.response.read.return_value = json.dumps(dict(
            id=1234, full_name="Shop/web", default_branch="main", has_issues=True)).encode()
        result = c.call("github.setup", dict(change, approve=plan["plan_sha256"]))
        self.assertEqual(result["issue_ownership"], "factory")
        self.assertFalse(c.need("sync", "source")["complete"])
        self.assertTrue(c.need("ticket", ticket["id"])["dispute"])
        binding, = c.call("github.inventory", dict(project="shop"))["bindings"]
        self.assertEqual(binding["issue_ownership"], "factory")
        self.assertIsNone(binding["label"])
        fx.response.read.return_value = json.dumps(items).encode()
        self.assertEqual(c.call("integrations.sync", dict(id="source"))["count"], 2)
        self.assertEqual(len(c.all("ticket")), 2)
        after = c.need("ticket", ticket["id"])
        self.assertEqual(after["external"], ticket["external"])
        self.assertFalse(after["authorized"] or after["dispute"])

    def test_direct_tracker_honors_shared_label_and_its_removal(self):
        fx = self.fixture(test_signals.Routes)
        f = fx.f
        route = fx.route("github", ["sync", "issue"], label="agent ready")
        self.assertEqual(route["issue_ownership"], "shared")
        fx.issues = [dict(number=1, state="open", updated_at="2026-01-01", title="First", labels=[]),
                     dict(number=2, state="open", updated_at="2026-01-01", title="Second", labels=[dict(name="Agent Ready")])]
        self.assertEqual(f("integrations.sync", id="github")["count"], 1)
        self.assertIn("labels=agent%20ready", fx.requests[-1][1])
        ticket, = f("list", kind="ticket")
        self.assertEqual(ticket["external"], "github/2")
        fx.issues[1]["labels"] = []
        self.assertEqual(f("integrations.sync", id="github")["count"], 0)
        self.assertTrue(f("record", kind="ticket", id=ticket["id"])["dispute"])
        f("integrations.send", route="github", key="new", action="issue", body=dict(title="Request"))
        self.assertEqual(fx.requests[-1][2]["labels"], ["agent ready"])
        args = dict(project="east", id="public", provider="github", auth="public", target="team/project",
                    actions=["sync"], origin="https://api.github.com")
        self.assertEqual(f("integrations.plan", **args, issue_ownership="shared")["label"], "millwright")
        self.assertIsNone(f("integrations.plan", **args)["label"])
        self.assertEqual(f.fail("integrations.plan", **dict(args, provider="jira", auth="raw", target="ABC"),
                                issue_ownership="shared"), "github_issues_only")
