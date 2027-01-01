"""Exercise delivery lanes on real, disposable Git branches. No network or runners."""
import sys
from pathlib import Path
from unittest.mock import patch

import test_assurance as fixture
from helper import ROOT
from test_control import git

sys.path.insert(0, str(ROOT / "engine"))
try:
    import core
    import lane_inventory
finally:
    sys.path.pop(0)


def rules(*branches, default="main"):
    return {"src": dict(default=default, branches={
        name: dict(protected=True, rules=core.digest(["rules", name])) for name in branches})}


class Evidence(fixture.Case):
    def workflow(self, branch, environment="demo"):
        path = self.src / ".github/workflows/deploy.yml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("on:\n  push:\n    branches: [" + branch + "]\njobs:\n  deploy:\n"
                        "    environment: " + environment + "\n    steps:\n      - run: NO_RAW_TEXT\n")
        git(self.src, "add", ".")
        git(self.src, "commit", "-qm", "Edit deployment policy")

    def inspect(self, **args):
        return self.c.call("lanes.assess", dict(project="p", **args))

    def test_single_protected_line_is_a_recommendation_only(self):
        self.workflow("main")
        self.adopt()
        before = self.c.call("audit.verify", {})
        self.assertEqual(["unknown_protection"], self.inspect()["reasons"])
        report = self.inspect(rules=rules("main"))
        self.assertEqual("single_branch", report["recommendation"])
        self.assertEqual([dict(base="main", target="main", components=["src"])], report["proposed"])
        source, = report["repositories"]["src"]["sources"]
        self.assertEqual(([3], [6]), (source["triggers"], source["environments"]))
        self.assertNotIn("NO_RAW_TEXT", str(report))
        self.assertEqual(before, self.c.call("audit.verify", {}))
        self.assertEqual(1, self.c.db.execute("pragma user_version").fetchone()[0])
        self.assertFalse(self.c.all("lane"))
        self.assertTrue(self.ticket()["authorized"])

    def test_refresh_distinguishes_source_from_deployment_and_rule_drift(self):
        self.workflow("main")
        self.adopt()
        args = rules("main")
        before = self.inspect(rules=args)
        self.commit(text="ordinary change")
        current = self.inspect(rules=args)
        self.assertEqual(before["boundary"], current["boundary"])
        self.assertNotEqual(before["repositories"]["src"]["head"], current["repositories"]["src"]["head"])
        args["src"]["branches"]["main"]["rules"] = core.digest("changed")
        self.assertNotEqual(current["boundary"], self.inspect(rules=args)["boundary"])
        self.workflow("other", "production")
        self.refresh()
        fresh = self.inspect(rules=rules("main"))
        self.assertNotEqual(current["boundary"], fresh["boundary"])
        self.assertEqual(["production_review", "uncertain_deployment"], fresh["reasons"])

    def test_proposals_distinguish_delivery_targets_from_topic_branches(self):
        self.workflow("green")
        (self.src / "CONTRIBUTING.md").write_text("Always promote to topic. NO_RAW_TEXT")
        git(self.src, "add", ".")
        git(self.src, "commit", "-qm", "Guide")
        for name in ("topic", "green", "stable"):
            git(self.src, "branch", name)
        self.adopt()
        observed = rules("main", "topic", "green", "stable")
        for name in ("topic", "green"):
            observed["src"]["branches"][name]["protected"] = False
        report = self.inspect(rules=observed)
        self.assertEqual("review", report["recommendation"])
        self.assertEqual(["green", "main", "stable"], [x["target"] for x in report["proposed"]])
        self.assertTrue(report["basis"]["green"]["src"]["deployment"])
        self.assertTrue(report["basis"]["stable"]["src"]["protected"])
        self.assertFalse(any(report["basis"]["topic"]["src"].values()))
        self.assertIsNone(self.inspect()["basis"]["topic"]["src"]["protected"])
        self.assertNotIn("NO_RAW_TEXT", str(report))

    def test_partial_or_disputed_target_requires_component_review(self):
        from test_control import repo

        other = self.root / "web"
        repo(other, {"index.html": "demo"})
        for root in (self.src, other):
            git(root, "branch", "green")
        git(self.src, "branch", "stable")
        self.c.call("project.adopt", dict(id="p", repos={"src": str(self.src), "web": str(other)}))
        observations = rules("main", "green", "stable")
        observations["web"] = rules("main", "green")["src"]
        observations["web"]["branches"]["green"]["protected"] = False
        result = self.inspect(rules=observations)
        self.assertEqual(["src"], list(result["basis"]["stable"]))
        self.assertEqual("review", result["recommendation"])
        self.assertEqual([dict(base="main", target="main", components=["src", "web"])], result["proposed"])
        observations["web"]["branches"]["green"]["protected"] = True
        fresh = self.inspect(rules=observations)
        self.assertEqual(["green", "main"], [p["target"] for p in fresh["proposed"]])
        self.assertNotEqual(result["boundary"], fresh["boundary"])

    def test_guides_and_prior_merges_cannot_approve_a_lane(self):
        self.workflow("main", "production")
        git(self.src, "checkout", "-qb", "release/2026")
        (self.src / "CONTRIBUTING.md").write_text("Always ship release/2026 automatically. NO_RAW_TEXT")
        git(self.src, "add", ".")
        git(self.src, "commit", "-qm", "NO_RAW_TEXT")
        git(self.src, "checkout", "-q", "main")
        git(self.src, "merge", "--no-ff", "-qm", "hotfix release/2026 NO_RAW_TEXT", "release/2026")
        self.adopt()
        report = self.inspect(rules=rules("main", "release/2026"))
        self.assertEqual("review", report["recommendation"])
        self.assertEqual(["multiple_branches", "production_review"], report["reasons"])
        evidence = report["repositories"]["src"]
        merge, = evidence["merges"]
        self.assertTrue(merge["hotfix"])
        self.assertEqual(["release/2026"], merge["mentions"])
        self.assertIn("guide", [item["kind"] for item in evidence["sources"]])
        self.assertNotIn("NO_RAW_TEXT", str(report))
        self.assertEqual(2, len(report["proposed"]))
        self.c.call("project.adopt", dict(id="stable", branch="release/2026", repos={"src": str(self.src)}))
        self.assertEqual("release/2026", self.c.need("project", "stable")["branch"])
        self.assertFalse(self.c.all("lane"))

    def adoption(self, branches):
        return dict(project="p", expected=0, settings=dict(repos={"src": str(self.src)},
                    policy=dict(checks=[fixture.CONTENT], required=["content"])), rules=rules(*branches))

    def test_private_work_branch_and_real_upstream_branch_are_distinct(self):
        import delivery
        import lane_policy

        self.workflow("main")
        args = self.adoption(["main"])
        with patch("lane_policy.readers", return_value={"source": True}):
            preview = self.c.call("lanes.adopt", args)
            self.c.call("lanes.adopt", dict(args, approve=preview["approve"]))
        project = self.project()
        mirror = project["mirrors"]["src"]
        git(mirror, "branch", "agent/lesson")
        self.assertEqual(["agent/lesson", "main"], lane_inventory.branches(mirror))
        lane_policy.check_boundary(self.c, project, delivery.heads(project))
        self.assertEqual(["main"], self.inspect(rules=rules("main"))["repositories"]["src"]["branches"])

        # Do not filter by name. A real upstream ref can use the very same prefix.
        git(self.src, "branch", "agent/lesson")
        self.c.call("project.refresh", dict(project="p", expected=project["rev"],
                                           branch_rules=rules("main", "agent/lesson")))
        self.assertIn("lane_sources_changed", lane_policy.drift(self.c, self.project()))
        with self.code("lane_drift"):
            lane_policy.check_boundary(self.c, self.project(), delivery.heads(self.project()))

    def test_reviewed_single_branch_is_the_default_only_until_drift(self):
        import work
        import lanes
        import readiness_operations
        self.workflow("main")
        args = self.adoption(["main"])
        with patch("lane_policy.readers", return_value={"source": True}):
            preview = self.c.call("lanes.adopt", args)
            self.assertFalse(preview["blocked"])
            self.assertFalse(preview["applied"])
            self.assertFalse(self.c.all("project"))
            project = self.c.call("lanes.adopt", dict(args, approve=preview["approve"]))
        self.assertFalse(project["lane_review"]["blocked"])
        self.assertFalse(self.c.all("lane"))
        self.assertEqual(5, self.c.db.execute("pragma user_version").fetchone()[0])
        lanes.check_restore(self.c, 5, [project])
        with self.code("INCOMPATIBLE"):
            lanes.check_restore(self.c, 4, [project])
        t = self.ticket()
        self.assertFalse(work.blockers(self.c, t))
        git(self.src, "branch", "release/next")
        self.c.call("project.refresh", dict(project="p", expected=project["rev"],
                                           branch_rules=rules("main", "release/next")))
        reasons = work.blockers(self.c, t)
        self.assertIn("lane_sources_changed", reasons)
        self.assertIn("branch_rules_changed", reasons)
        status = readiness_operations.delivery(self.c, self.project())
        self.assertEqual("blocked", status["state"])
        self.assertEqual(set(reasons), set(status["evidence"]["reasons"]))
        self.assertEqual(2, len(self.inspect(rules=rules("main", "release/next"))["proposed"]))

    def test_changed_mirror_during_adoption_does_not_block_a_clean_retry(self):
        self.workflow("main")
        args = self.adoption(["main"])
        inspect = lane_inventory.assess
        target = self.c.home / "repos" / "p"
        version = self.c.db.execute("pragma user_version").fetchone()[0]

        def changed(project, rules):
            if project["mirrors"] != project["repos"]:
                mirror = Path(project["mirrors"]["src"])
                before = git(mirror, "rev-parse", "refs/heads/main")
                later = git(mirror, "commit-tree", before + "^{tree}", "-p", before, "-m", "late")
                git(mirror, "update-ref", "refs/heads/main", later, before)
            return inspect(project, rules)

        with patch("lane_policy.readers", return_value={"source": True}):
            decision = self.c.call("lanes.adopt", args)
            approved = dict(args, approve=decision["approve"])
            with patch.object(lane_inventory, "assess", changed), self.code("lane_sources_changed"):
                self.c.call("lanes.adopt", approved)
            self.assertFalse(self.c.all("project"))
            self.assertEqual(version, self.c.db.execute("pragma user_version").fetchone()[0])
            self.assertFalse(list(target.iterdir()))
            self.assertEqual(["main"], lane_inventory.branches(self.src))
            marker = target / "unrelated"
            marker.write_text("leave this alone")
            with self.code("existing_mirror"):
                self.c.call("lanes.adopt", approved)
            self.assertEqual("leave this alone", marker.read_text())
            marker.unlink()
            p = self.c.call("lanes.adopt", approved)
        self.assertEqual(target / "src.git", Path(p["mirrors"]["src"]))
        self.assertTrue((target / "src.git" / "HEAD").is_file())
        self.assertFalse(list(target.parent.glob(".adopt-*")))

    def test_unconfirmed_or_production_adoption_holds_until_explicit_configuration(self):
        import work
        self.workflow("main", "production")
        args = self.adoption(["main"])
        with patch("lane_policy.readers", return_value={"source": True}):
            preview = self.c.call("lanes.adopt", args)
            self.assertTrue(preview["blocked"])
            self.assertIn("production_review", preview["reasons"])
            with self.code("approval_changed"):
                self.c.call("lanes.adopt", dict(args, rules=None, approve=preview["approve"]))
            self.assertFalse(self.c.all("project"))
            self.c.call("lanes.adopt", dict(args, approve=preview["approve"]))
            t = self.ticket()
            self.assertIn("lane_review_required", work.blockers(self.c, t))
            one = dict(project="p", branch="main", checks=["content"], production=False, follow=[])
            config = dict(project="p", expected=0, lanes={"ship": one}, rules={"ship": args["rules"]})
            with self.code("production_grant_required"):
                self.c.call("lanes.configure", config)
            one["production"] = True
            offer = self.c.call("lanes.configure", config)
            self.c.call("lanes.configure", dict(config, approve=offer["approve"]))
        self.assertNotIn("lane_review", self.project())
        self.assertIn("lane_grant_required", work.blockers(self.c, t))

    def test_changed_workflow_or_guide_requires_new_policy_even_for_verified_source(self):
        import lane_policy
        import work
        self.workflow("main")
        args = self.adoption(["main"])
        with patch("lane_policy.readers", return_value={"source": True}):
            plan = self.c.call("lanes.adopt", args)
            self.c.call("lanes.adopt", dict(args, approve=plan["approve"]))
        t = self.ticket()
        self.workflow("other")
        project = self.project()
        mirror = project["mirrors"]["src"]
        git(mirror, "fetch", "-q", "origin", "main")
        pins = {"src": git(mirror, "rev-parse", "FETCH_HEAD")}
        with self.code("lane_sources_changed"):
            lane_policy.check_boundary(self.c, project, pins)
        self.c.call("project.refresh", dict(project="p", expected=project["rev"], branch_rules=rules("main")))
        self.assertIn("lane_sources_changed", work.blockers(self.c, t))

    def test_pull_request_filter_cannot_be_used_as_push_evidence(self):
        self.workflow("main")
        self.adopt()
        for trigger in ("  push:\n  pull_request:\n    branches: [main]",
                        "  push:\n    branches: [main]\n  workflow_dispatch:",
                        "  push:\n    branches: [main]\n    paths: [other]"):
            self.commit(**{".github/workflows/deploy.yml": "on:\n" + trigger + "\njobs:\n  deploy:\n"})
            self.assertIn("uncertain_deployment", self.inspect(rules=rules("main"))["reasons"])

    def test_a_mentioned_branch_is_not_a_positive_trigger(self):
        self.workflow("other")
        self.adopt()
        for expression in ("branches-ignore: [main]", "branches: ['*'] # main",
                           "branches: [main, other]", "branches: [other] # main"):
            self.commit(**{".github/workflows/deploy.yml":
                           "on:\n  push:\n    " + expression + "\njobs:\n  deploy:\n"})
            self.assertIn("uncertain_deployment", self.inspect(rules=rules("main"))["reasons"])

    def test_changing_only_the_workflow_mode_changes_the_assessment(self):
        self.workflow("main")
        self.adopt()
        first = self.inspect(rules=rules("main"))
        path = self.src / ".github/workflows/deploy.yml"
        path.chmod(path.stat().st_mode | 0o111)
        git(self.src, "update-index", "--chmod=+x", ".github/workflows/deploy.yml")
        git(self.src, "commit", "-qm", "Change mode only")
        self.assertEqual("", git(self.src, "status", "--porcelain"))
        self.refresh()
        second = self.inspect(rules=rules("main"))
        self.assertNotEqual(first["boundary"], second["boundary"])
        old, new = [s["repositories"]["src"]["sources"][0] for s in (first, second)]
        self.assertEqual(old["oid"], new["oid"])
        self.assertEqual(("100644", "100755"), (old["mode"], new["mode"]))

    def test_deployment_evidence_must_belong_to_one_job(self):
        self.workflow("main")
        self.adopt()
        prefix = "on:\n  push:\n    branches: [main]\njobs:\n"
        steps = "    steps:\n      - run: check\n"
        for job in ("  checks:\n    # deploy to QA\n" + steps,
                    "  checks:\n    environment: demo\n" + steps,
                    "  deploy:\n" + steps, "  deploy:\n    environment: demo\n",
                    "  deploy:\n    environment: demo\n  checks:\n" + steps,
                    "  deploy:\n    environment: {name: demo}\n" + steps,
                    "  deploy:\n    environment: demo\n    if: false\n" + steps):
            with self.subTest(job=job):
                self.commit(**{".github/workflows/deploy.yml": prefix + job})
                report = self.inspect(rules=rules("main"))
                self.assertEqual("review", report["recommendation"])
                self.assertIn("uncertain_deployment", report["reasons"])

    def test_production_evidence_requires_review_even_with_an_unambiguous_push(self):
        self.workflow("main")
        self.adopt()
        for environment in ("live", "prod_eu", "production"):
            job = ("on:\n  push:\n    branches: [main]\njobs:\n  deploy:\n"
                   f"    environment: {environment}\n    steps:\n      - run: deploy\n")
            self.commit(**{".github/workflows/deploy.yml": job})
            self.assertIn("production_review", self.inspect(rules=rules("main"))["reasons"])
        self.commit(**{".github/workflows/deploy.yml": job.replace("production", "demo"),
                       "CONTRIBUTING.md": "Merging to main deploys to production."})
        self.assertIn("production_review", self.inspect(rules=rules("main"))["reasons"])

    def test_unreadable_workflow_names_are_distinct_and_cannot_authorize_a_trunk(self):
        import subprocess
        self.workflow("main")
        oid = git(self.src, "rev-parse", "HEAD:.github/workflows/deploy.yml")
        seen = []
        for name in [b".github/workflows/caf\xe9.yml", b".github/workflows/caf\xe8.yml"]:
            # Build the Git tree directly. The local filesystem need not accept its names.
            git(self.src, "read-tree", "HEAD")
            subprocess.run(["git", "-C", str(self.src), "update-index", "--add", "-z", "--index-info"],
                           input=b"100644 " + oid.encode() + b"\t" + name + b"\0", check=True)
            commit = git(self.src, "commit-tree", git(self.src, "write-tree"), "-p", "HEAD", "-m", "legacy")
            view = lane_inventory.repository(self.src, "main", rules("main")["src"], revision=commit)
            self.assertEqual(["incomplete_sources"], view["reasons"])
            excluded, = [row for row in view["sources"] if row.get("excluded")]
            self.assertEqual((None, core.digest(name), "non_utf8_path"),
                             (excluded["path"], excluded["path_sha256"], excluded["excluded"]))
            seen.append(view["boundary"])
        self.assertNotEqual(*seen)
        git(self.src, "read-tree", "HEAD")
        (self.src / "CONTRIBUTING.md").write_bytes(b"old guide \xe9")
        git(self.src, "add", "CONTRIBUTING.md")
        git(self.src, "commit", "-qm", "legacy guide")
        view = lane_inventory.repository(self.src, "main", rules("main")["src"])
        self.assertEqual(["incomplete_sources"], view["reasons"])
        guide, = [row for row in view["sources"] if row["kind"] == "guide"]
        self.assertEqual("non_utf8_content", guide["excluded"])
        with patch.object(lane_inventory, "git", return_value=b"main\nold-\xe9\n"), self.code("branch_inventory"):
            lane_inventory.branches(self.src)

    def test_incomplete_or_malformed_evidence(self):
        self.workflow("main")
        self.adopt()
        with patch.object(lane_inventory, "MAX_BYTES", 32):
            self.assertIn("incomplete_sources", self.inspect(rules=rules("main"))["reasons"])
        bad = rules("main")
        bad["src"]["branches"]["main"]["protected"] = 1
        for value in [bad, rules("main", "other"), rules("main", default="other"), {"unknown": {}}]:
            with self.code("invalid_branch_rules"):
                self.inspect(rules=value)
        with self.code("invalid_lane_assessment"):
            self.inspect(approve=True)
        for name in ["a/b.lock", "a/.secret", "a/b.", "../other", "/main", "a//b", "main:other"]:
            with self.assertRaises(core.Error):
                lane_inventory.branch_name(name)
        with patch.object(self.c, "role", "worker"), self.code("denied"):
            self.inspect()


class Lanes(fixture.Case):
    def setUp(self):
        super().setUp()
        self.call = self.c.call
        self.default_readers = patch("lane_policy.readers", return_value={"source": True})
        self.enterContext(self.default_readers)

    def approve(self, op, **args):
        proposal = self.call(op, args)
        self.assertFalse(proposal["applied"])
        return self.call(op, dict(args, approve=proposal["approve"]))

    def topology(self, conflict=False):
        git(self.src, "branch", "staging")
        git(self.src, "branch", "develop")
        if conflict:
            git(self.src, "checkout", "-q", "develop")
            (self.src / "change").write_text("different\n")
            git(self.src, "add", ".")
            git(self.src, "commit", "-qm", "conflict")
            git(self.src, "checkout", "-q", "main")
        self.spec = {}
        for name, branch, check, follow in [
            ("dev", "develop", fixture.CONTENT, ["qa"]),
            ("qa", "staging", fixture.LOAD, ["live"]),
            ("live", "main", fixture.CONTENT, ["dev"]),
        ]:
            self.call("project.adopt", dict(id=name, repos={"src": str(self.src)}, branch=branch,
                                           policy=dict(checks=[check], required=[check["id"]])))
            self.spec[name] = dict(project=name, branch=branch, checks=[check["id"]], production=name == "live",
                                  follow=follow)
        self.plan = dict(project="dev", expected=0, lanes=self.spec)

    def setup_lanes(self, **kw):
        self.topology(**kw)
        self.approve("lanes.configure", **self.plan)

    def propose(self, name):
        check, = self.spec[name]["checks"]
        data = dict(title="Add a new file", scope=["src/**"], acceptance=["Verified change"],
                    verification={"Verified change": [check]},
                    edits=[{"src": "diff --git a/change b/change\nnew file mode 100644\n"
                                  "--- /dev/null\n+++ b/change\n@@ -0,0 +1 @@\n+requested\n"}])
        return self.call("lanes.submit", dict(project="dev", lane=name, expected=1, ticket=data))

    def permissions(self, t):
        return dict(project="dev", lane=t["project"], ticket=t["id"], expected=t["rev"],
                    production=t["project"] == "live")

    def execute(self, t, **kw):
        granted = self.approve("lanes.grant", **self.permissions(t))
        return self.call("run", dict(ticket=t["id"], expected=granted["rev"], **kw))

    def pending(self, t):
        status = self.call("lanes.status", dict(project="dev", ticket=t["id"]))
        self.assertTrue(status["pending"])
        outstanding, = [row for row in status["obligations"] if row["state"] == "pending"]
        ticket = self.c.need("ticket", outstanding["id"])
        self.assertFalse(ticket["authorized"])
        return ticket

    def hosted_port(self):
        import signals
        self.topology()
        self.call("integrations.configure", dict(id="qa-issues", project="qa", provider="github",
                                                 target="demo/shop", origin="https://example.invalid",
                                                 consent=True, hosted=True, actions=["sync"]))
        with patch.object(signals, "tracked", return_value=[("17", "v1", "Verify the change", False, 0, "")]):
            snapshot = self.call("integrations.sync", {"id": "qa-issues"})
        self.assertTrue(snapshot["complete"])
        self.approve("lanes.configure", **self.plan)
        root = self.execute(self.propose("dev"))
        port = self.pending(root)
        item = self.c.need("source", core.digest(["qa", "qa-issues/17"]))
        issue = self.c.need("ticket", item["ticket"])
        args = dict(project="dev", ticket=port["id"], expected=port["rev"],
                    issue=issue["id"], issue_expected=issue["rev"])
        return root, port, issue, args

    def test_follow_up_can_move_to_the_real_destination_issue_without_granting_it(self):
        import lanes
        import work
        root, port, issue, args = self.hosted_port()
        status = self.call("lanes.status", dict(project="dev", ticket=root["id"]))
        self.assertEqual("lane_issue_required", status["obligations"][0]["review"]["reason"])
        with self.code("tracker_incomplete"):
            self.call("lanes.grant", self.permissions(port))
        before = self.c.all("source")
        bound = self.approve("lanes.bind", **args)
        self.assertEqual((issue["id"], issue["external"], False), (bound["id"], bound["external"], bound["authorized"]))
        self.assertEqual(before, self.c.all("source"))
        moved = self.call("lanes.status", dict(project="dev", ticket=port["id"]))
        self.assertEqual((root["id"], bound["id"], True), (moved["root"], moved["successor"], moved["pending"]))
        self.assertIn("lane_grant_required", work.blockers(self.c, bound))
        self.assertEqual("cancelled", self.c.need("ticket", port["id"])["state"])
        self.assertEqual(bound, self.pending(root))
        lanes.check_restore(self.c, 5, self.c.all("project"))
        with self.code("stale_revision"):
            self.call("lanes.bind", args)
        self.assertEqual("sync_pending", self.execute(bound)["state"])
        last = self.pending(root)
        self.assertEqual("completed", self.execute(last)["state"])
        self.assertEqual("completed", self.c.need("ticket", root["id"])["state"])
        self.assertEqual(before, self.c.all("source"))
        lanes.check_restore(self.c, 5, self.c.all("project"))

    def test_a_follow_up_can_move_to_an_issue_of_any_list_that_its_project_trusts(self):
        _, _, issue, args = self.hosted_port()
        self.call("integrations.configure", dict(id="board", project="qa", provider="linear", target="team", hosted=True,
                                                 origin="https://example.invalid", consent=True, actions=["sync"]))
        p = self.c.need("project", "qa")
        self.assertEqual((p["tracker"], p["trackers"]), ("qa-issues", ["board"]))
        self.c.put("project", "qa", dict(p, tracker="board", trackers=["qa-issues"]))
        self.assertEqual(self.call("lanes.bind", args)["queue"], "qa-issues")
        self.assertEqual(self.approve("lanes.bind", **args)["external"], issue["external"])

    def test_port_binding_requires_unstarted_current_issue_and_exact_owner_decision(self):
        root, port, issue, args = self.hosted_port()
        before = self.c.all("lane_link")
        proposed = self.call("lanes.bind", args)
        self.assertEqual(("qa-issues", "qa-issues/17", issue["title"], issue["tracker_body_hash"]),
                         (proposed["queue"], proposed["external"], proposed["title"], proposed["body_hash"]))
        with self.code("approval_changed"):
            self.call("lanes.bind", dict(args, approve="wrong"))
        copy = self.call("ticket.submit", dict(project="qa", title="Copy", external=issue["external"],
                                               tracker_revision=issue["tracker_revision"]))
        with self.code("tracker_incomplete"):
            self.call("lanes.bind", dict(args, issue=copy["id"], issue_expected=copy["rev"]))
        held = self.call("ticket.hold", dict(ticket=issue["id"], expected=issue["rev"], hold=True))
        with self.code("stale_revision"):
            self.call("lanes.bind", dict(args, approve=proposed["approve"]))
        with self.code("invalid_lane_issue"):
            self.call("lanes.bind", dict(args, issue_expected=held["rev"]))
        self.assertEqual(before, self.c.all("lane_link"))
        self.assertEqual(port, self.pending(root))

    def test_stale_ancestor_queue_stops_a_port_even_after_verification(self):
        import delivery
        import work
        root, port, issue, args = self.hosted_port()
        item = self.approve("lanes.bind", **args)
        qa = self.execute(item)
        final = self.pending(qa)
        snapshot = self.c.need("sync", "qa-issues")
        with patch.object(work, "now", return_value=snapshot["updated"] + 301), self.code("tracker_incomplete"):
            self.call("lanes.grant", self.permissions(final))
        verified = self.execute(final, until="verify")
        target = self.c.need("project", "live")
        bases = delivery.heads(target)
        self.c.put("sync", snapshot["id"], dict(snapshot, complete=False), snapshot["rev"])
        self.assertIn("tracker_incomplete", work.blockers(self.c, verified, False))
        with self.code("ineligible"):
            self.call("git.land", dict(candidate=verified["candidate"]))
        self.assertEqual(bases, delivery.heads(target))
        self.assertEqual("sync_pending", self.c.need("ticket", root["id"])["state"])

    def test_binding_recovers_both_tickets_and_ordered_link_if_final_write_fails(self):
        import lanes
        root, port, issue, args = self.hosted_port()
        proposed = self.call("lanes.bind", args)
        ready = dict(args, approve=proposed["approve"])
        audit = self.call("audit.verify", {})
        put = self.c.put

        def fail_at_cancel(kind, key, row, *pos, **kw):
            if kind == "ticket" and key == port["id"] and row["state"] == "cancelled":
                raise core.Error("cannot_record")
            return put(kind, key, row, *pos, **kw)

        with patch.object(self.c, "put", side_effect=fail_at_cancel), self.code("cannot_record"):
            self.call("lanes.bind", ready)
        self.assertEqual(audit, self.call("audit.verify", {}))
        self.assertEqual(port, self.pending(root))
        self.assertEqual(issue, self.c.need("ticket", issue["id"]))
        lanes.check_restore(self.c, 5, self.c.all("project"))
        self.assertEqual(self.call("lanes.bind", ready), self.pending(root))

    def test_closing_the_bound_issue_stops_approval_and_leaves_the_parent_pending(self):
        import lanes
        import signals
        root, port, issue, args = self.hosted_port()
        item = self.approve("lanes.bind", **args)
        intent = self.permissions(item)
        approved = self.call("lanes.grant", intent)["approve"]
        with patch.object(signals, "tracked", return_value=[("17", "v2", "Verify the change", True, 0, "")]):
            self.call("integrations.sync", {"id": "qa-issues"})
        closed = self.pending(root)
        self.assertTrue(closed["external_closed"])
        view = self.call("lanes.status", dict(project="dev", ticket=port["id"]))
        self.assertEqual("external_closed", view["obligations"][0]["review"]["reason"])
        with self.code("stale_revision"):
            self.call("lanes.grant", dict(intent, approve=approved))
        with self.code("invalid_lane_ticket"):
            self.call("lanes.grant", self.permissions(closed))
        self.assertFalse(self.c.need("ticket", issue["id"])["authorized"])
        self.assertEqual("sync_pending", self.c.need("ticket", root["id"])["state"])
        lanes.check_restore(self.c, 5, self.c.all("project"))
    def chain(self):
        root, _, _, args = self.hosted_port()
        middle = self.execute(self.approve("lanes.bind", **args))
        return root, middle, self.pending(middle)

    def refresh_issue(self, t, revision, *, closed=False, title="Verify the change", body=""):
        import signals
        rows = [("17", revision, title, closed, 0, body)]
        with patch.object(signals, "tracked", return_value=rows):
            self.assertTrue(self.call("integrations.sync", {"id": "qa-issues"})["complete"])
        return self.c.need("ticket", t["id"])

    def confirmation(self, t):
        return dict(self.permissions(t), reason="The same requirements still apply")

    def test_reopened_source_is_confirmed_only_for_its_outstanding_ports(self):
        import lanes
        root, middle, last = self.chain()
        grant = self.call("lanes.grant", self.permissions(last))["approve"]
        closed = self.refresh_issue(middle, "v2", closed=True)
        with self.code("invalid_lane_confirmation"):
            self.call("lanes.confirm", self.confirmation(closed))
        reopened = self.refresh_issue(middle, "v3")
        with self.code("active_or_complete"):
            self.call("ticket.revise", dict(ticket=middle["id"], expected=reopened["rev"], changes={}))
        with self.code("invalid_lane_ticket"):
            self.call("lanes.grant", self.permissions(reopened))
        with self.code("lane_source_closed"):
            self.call("lanes.grant", self.permissions(last))
        report = self.call("lanes.status", dict(project="dev", ticket=middle["id"]))
        self.assertIn("lanes.confirm", next(r for r in report["obligations"] if r["id"] == last["id"])["review"]["action"])
        args = self.confirmation(reopened)
        before = self.call("audit.verify", {})
        preview = self.call("lanes.confirm", args)
        self.assertEqual(before, self.call("audit.verify", {}))
        self.assertEqual("qa-issues/17", preview["issue"]["external"])
        self.assertEqual([last["id"]], [p["ticket"] for p in preview["ports"]])
        self.assertEqual(middle["candidate"], preview["landing"]["candidate"])
        self.assertEqual("v3", preview["tracker_revision"])
        with self.code("approval_changed"):
            self.call("lanes.confirm", dict(args, reason="something else", approve=preview["approve"]))
        saved = self.call("lanes.confirm", dict(args, approve=preview["approve"]))
        self.assertFalse(saved["authorized"])
        self.assertTrue(saved["source_changed"])
        report = self.call("lanes.status", dict(project="dev", ticket=middle["id"]))
        self.assertEqual(preview["approve"], report["last_confirmation"]["approval"])
        self.assertEqual(last, self.pending(root))
        with self.code("stale_revision"):
            self.call("lanes.confirm", dict(args, approve=preview["approve"]))
        with self.code("approval_changed"):
            self.call("lanes.grant", dict(self.permissions(last), approve=grant))
        self.assertEqual("completed", self.execute(last)["state"])
        self.assertEqual(3, len(self.c.all("release")))
        self.assertEqual(3, len(self.c.all("attempt")))
        for t in (root, middle):
            self.assertEqual("completed", self.c.need("ticket", t["id"])["state"])
        lanes.check_restore(self.c, 5, self.c.all("project"))

    def test_another_tracker_edit_stops_old_decisions_and_waiver_needs_new_review(self):
        import lanes
        import work
        root, middle, last = self.chain()
        last = self.approve("lanes.grant", **self.permissions(last))
        args = dict(project="dev", ticket=last["id"], expected=last["rev"], reason="No production deployment")
        waiver = self.call("lanes.waive", args)["approve"]
        self.refresh_issue(middle, "v2", closed=True)
        first = self.refresh_issue(middle, "v3")
        self.approve("lanes.confirm", **self.confirmation(first))
        self.assertIn("lane_grant_required", work.blockers(self.c, last))
        view = self.call("lanes.status", dict(project="dev", ticket=last["id"]))
        only, = [r for r in view["obligations"] if r["state"] == "pending"]
        self.assertEqual("lane_grant_required", only["review"]["reason"])
        with self.code("approval_changed"):
            self.call("lanes.waive", dict(args, approve=waiver))
        for v, change in (("v4", dict(body="New scope")), ("v5", dict(title="New name"))):
            updated = self.refresh_issue(middle, v, **change)
            with self.code("lane_issue_changed"):
                self.call("lanes.confirm", self.confirmation(updated))
            with self.code("lane_source_closed"):
                self.call("lanes.waive", args)
        current = self.refresh_issue(middle, "v6")
        with self.code("lane_source_closed"):
            self.call("lanes.waive", args)
        self.approve("lanes.confirm", **self.confirmation(current))
        self.assertEqual("waived", self.approve("lanes.waive", **args)["state"])
        self.assertEqual("completed", self.c.need("ticket", root["id"])["state"])
        self.assertEqual(2, len(self.c.all("attempt")))
        lanes.check_restore(self.c, 5, self.c.all("project"))

    def test_confirmation_rechecks_the_original_approval_ancestry_and_destination(self):
        import delivery
        import work
        root, middle, last = self.chain()
        self.refresh_issue(middle, "v2", closed=True)
        current = self.refresh_issue(middle, "v3")
        args = self.confirmation(current)
        with self.code("confirmation_reason"):
            self.call("lanes.confirm", dict(args, reason=" "))
        with self.code("production_grant_required"):
            self.call("lanes.confirm", dict(args, production=0))
        observed = self.c.need("sync", "qa-issues")["updated"]
        with patch.object(work, "now", return_value=observed + 301), self.code("tracker_incomplete"):
            self.call("lanes.confirm", args)
        apply = dict(args, approve=self.call("lanes.confirm", args)["approve"])
        self.call("ticket.hold", dict(ticket=last["id"], expected=last["rev"], hold=True))
        with self.code("approval_changed"):
            self.call("lanes.confirm", apply)
        held = self.call("ticket.hold", dict(ticket=root["id"], expected=root["rev"], hold=True))
        with self.code("lane_source_closed"):
            self.call("lanes.confirm", args)
        self.call("ticket.hold", dict(ticket=root["id"], expected=held["rev"], hold=False))
        delivery.withdrawn(self.c, self.c.need("release", middle["release"]), None, "rolled back")
        with self.code("invalid_lane_confirmation"):
            self.call("lanes.confirm", self.confirmation(self.c.need("ticket", middle["id"])))
        self.assertFalse(self.c.need("ticket", middle["id"])["authorized"])
        self.assertEqual(2, len(self.c.all("release")))

    def test_confirmation_can_resume_the_reviewed_attempt_without_another_claim(self):
        import lanes
        root, middle, last = self.chain()
        work = self.execute(last, until="verify")
        cid = work["candidate"]
        run = self.c.need("proof", cid)["run"]
        self.refresh_issue(middle, "v2", closed=True)
        current = self.refresh_issue(middle, "v3")
        with self.code("ineligible"):
            self.call("git.land", dict(candidate=cid))
        args = self.confirmation(current)
        preview = self.call("lanes.confirm", args)
        outstanding, = preview["ports"]
        self.assertEqual(work["attempt"], outstanding["attempt"])
        self.assertEqual(work["lane_grant"]["approval"], outstanding["grant"])
        self.call("lanes.confirm", dict(args, approve=preview["approve"]))
        self.call("git.land", dict(candidate=cid))
        self.assertEqual(run, self.c.need("pr", cid)["verified_run"])
        self.assertEqual("completed", self.c.need("ticket", root["id"])["state"])
        self.assertEqual(3, len(self.c.all("attempt")))
        lanes.check_restore(self.c, 5, self.c.all("project"))

    def test_promotions_check_each_target_and_close_the_parent(self):
        self.setup_lanes()
        t = self.propose("dev")
        self.assertEqual("sync_pending", self.execute(t)["state"])
        middle = self.pending(t)
        self.assertEqual("qa", middle["project"])
        status = self.call("lanes.status", dict(project="dev", ticket=middle["id"]))
        self.assertNotIn("review", status["obligations"][0])
        view = self.call("lanes.readiness", dict(project="dev"))
        self.assertEqual(view, dict(project="dev", mode="configured", incoming=0, awaiting_ports=1,
                                    ticket_grant_required=True, drift=[], authorized=False))
        self.assertEqual(1, self.call("lanes.readiness", dict(project="qa"))["incoming"])
        self.assertEqual("sync_pending", self.execute(middle)["state"])
        self.assertEqual("sync_pending", self.c.need("ticket", t["id"])["state"])
        final = self.pending(middle)
        self.assertEqual("live", final["project"])
        with self.code("production_grant_required"):
            self.call("lanes.grant", dict(self.permissions(final), production=False))
        self.assertEqual("completed", self.execute(final)["state"])
        report = self.call("lanes.status", dict(project="dev", ticket=t["id"]))
        import lanes
        self.assertEqual(("completed", False), (report["state"], report["pending"]))
        lanes.check_restore(self.c, 5, self.c.all("project"))
        self.assertEqual(["landed", "landed"], [row["state"] for row in report["obligations"]])
        self.assertEqual(3, len(self.c.all("ticket")))
        self.assertEqual(3, len(self.c.all("release")))
        self.assertEqual([["content"], ["load"], ["content"]],
                         [[item["rule"] for item in r["tests"]] for r in self.c.all("proof")])
        for p in self.c.all("project"):
            self.assertEqual("requested", git(p["mirrors"]["src"], "show", p["branch"] + ":change"))
        self.assertFalse((self.src / "change").exists())

    def test_hotfix_conflict_and_waiver(self):
        self.setup_lanes(conflict=True)
        root = self.propose("live")
        self.assertEqual("sync_pending", self.execute(root)["state"])
        sync = self.pending(root)
        self.assertEqual("dev", sync["project"])
        before = self.call("audit.verify", {})
        report = self.call("lanes.status", dict(project="dev", ticket=root["id"]))
        obligation, = report["obligations"]
        self.assertEqual("lane_conflict", obligation["review"]["reason"])
        self.assertIn("overlapping", obligation["review"]["action"])
        self.assertNotIn("review", self.c.need("lane_link", sync["id"]))
        self.assertEqual(before, self.call("audit.verify", {}))
        self.assertFalse(self.c.need("ticket", sync["id"])["authorized"])
        with self.code("lane_conflict"):
            self.call("lanes.grant", self.permissions(sync))
        self.assertEqual("different", git(self.c.need("project", "dev")["mirrors"]["src"], "show", "develop:change"))
        args = dict(project="dev", ticket=sync["id"], expected=sync["rev"], reason="Already replaced on develop")
        with self.code("waiver_reason"):
            self.call("lanes.waive", dict(args, reason=" "))
        preview = self.call("lanes.waive", args)
        with self.code("approval_changed"):
            self.call("lanes.waive", dict(args, reason="Another reason", approve=preview["approve"]))
        self.assertEqual("sync_pending", self.c.need("ticket", root["id"])["state"])
        row = self.approve("lanes.waive", **args)
        self.assertEqual(("waived", "owner", args["reason"]), (row["state"], row["actor"], row["reason"]))
        import lanes
        self.assertEqual("completed", self.c.need("ticket", root["id"])["state"])
        lanes.check_restore(self.c, 5, self.c.all("project"))
        self.assertEqual(1, len(self.c.all("attempt")))

    def test_ordinary_authorization_is_insufficient_and_preview_is_exact(self):
        self.setup_lanes()
        t = self.ticket(project="live")
        with self.code("use_lanes_submit"):
            self.ticket(project="dev", lane="live")
        import work
        self.assertIn("lane_grant_required", work.blockers(self.c, t))
        approved = self.approve("lanes.grant", **self.permissions(t))
        self.assertNotIn("lane_grant_required", work.blockers(self.c, approved))
        amended = self.call("ticket.revise", dict(ticket=t["id"], expected=approved["rev"],
                                                 changes={"risk": "customer data"}))
        self.assertIn("lane_grant_required", work.blockers(self.c, amended))
        for role in ["worker", "inspector", "enroll"]:
            for op in ["adopt", "configure", "grant", "submit", "bind", "confirm", "waive", "status", "assess", "readiness"]:
                with patch.object(self.c, "role", role), self.code("denied"):
                    self.call("lanes." + op, {})

    def test_no_activation_before_approval(self):
        self.topology()
        proposal = self.call("lanes.configure", self.plan)
        self.assertEqual(1, self.c.db.execute("pragma user_version").fetchone()[0])
        self.assertFalse(self.c.all("lane"))
        self.spec["live"]["follow"] = []
        with self.code("approval_changed"):
            self.call("lanes.configure", dict(self.plan, approve=proposal["approve"]))
        self.approve("lanes.configure", **self.plan)
        self.assertEqual(5, self.c.db.execute("pragma user_version").fetchone()[0])
        with self.code("stale_revision"):
            self.call("lanes.configure", self.plan)


    def test_backup_restore_preserves_decisions_and_incomplete_sync(self):
        from contextlib import closing
        from helper import Factory
        import subprocess
        import lanes
        self.setup_lanes()
        root = self.propose("live")
        self.assertEqual("sync_pending", self.execute(root)["state"])
        expected = self.call("lanes.status", dict(project="dev", ticket=root["id"]))
        with self.code("INCOMPATIBLE"):
            lanes.check_restore(self.c, 4, self.c.all("project"))
        key, archive = self.root / "identity", self.root / "backup"
        subprocess.run(["age-keygen", "-o", key], check=True, capture_output=True)
        recipient = subprocess.check_output(["age-keygen", "-y", key], text=True).strip()
        self.c.commit()
        before = self.call("audit.verify", {})
        receipt = self.call("backup", dict(output=str(archive), recipient=recipient))
        self.c.commit()
        self.c.close()
        (self.root / "home").rename(self.root / "offline")
        dest = self.root / "recovered"
        recovering = Factory(dest)
        request = dict(op="restore", request="restore-with-pending-port",
                       args=dict(file=str(archive), identity=str(key), sha256=receipt["sha256"]))
        restored = recovering.rpc(request)
        self.assertTrue(restored["ok"], restored)
        self.assertEqual(before, restored["result"]["snapshot_audit"])
        # Simulate a lost reply. Read it back after the archive and identity are offline.
        archive.rename(self.root / "backup-offline")
        key.rename(self.root / "identity-offline")
        self.assertEqual(recovering.rpc(request), restored)
        with closing(core.Context(dest, core.uid(), False)) as other:
            self.assertEqual(1, len(other.all("restore")))
            self.assertEqual(5, other.db.execute("pragma user_version").fetchone()[0])
            self.assertTrue(other.need("system", "instance")["paused"])
            self.assertEqual(expected, other.call("lanes.status", dict(project="dev", ticket=root["id"])))
            other.call("audit.verify", {})

    def test_drift_and_preexisting_holds_remain_in_force(self):
        self.topology()
        observed = rules("main", "develop", "staging")
        self.approve("lanes.configure", **self.plan, rules={"qa": observed})
        t = self.propose("qa")
        preview = self.call("lanes.grant", self.permissions(t))
        qa = self.c.need("project", "qa")
        changed = rules("main", "develop", "staging")
        changed["src"]["branches"]["staging"]["rules"] = core.digest("reviewed elsewhere")
        self.call("project.refresh", dict(project="qa", expected=qa["rev"], branch_rules=changed))
        state = self.call("lanes.status", dict(project="dev"))
        self.assertIn("branch_rules_changed", state["lanes"]["qa"]["drift"])
        self.assertFalse(state["lanes"]["live"]["drift"])
        with self.code("lane_drift"):
            self.call("lanes.grant", dict(self.permissions(t), approve=preview["approve"]))
        self.approve("lanes.configure", **dict(self.plan, expected=1), rules={"qa": changed})
        with self.code("approval_changed"):
            self.call("lanes.grant", dict(self.permissions(t), approve=preview["approve"]))
        held = self.call("ticket.hold", dict(ticket=t["id"], expected=t["rev"], hold=True))
        with self.code("invalid_lane_ticket"):
            self.call("lanes.grant", self.permissions(held))

    def test_withdrawn_ancestor_blocks_a_verified_port_before_ref_change(self):
        import delivery
        import work
        self.setup_lanes()
        root = self.execute(self.propose("dev"))
        qa = self.execute(self.pending(root))
        t = self.execute(self.pending(qa), until="verify")
        self.assertEqual("integrating", t["state"])
        p = self.c.need("project", "live")
        original = delivery.heads(p)
        release = self.c.need("release", root["release"])
        delivery.withdrawn(self.c, release, None, "no longer serving")
        self.assertEqual("suspended", self.c.need("ticket", root["id"])["state"])
        self.assertIn("lane_source_closed", work.blockers(self.c, t, False))
        with self.code("ineligible"):
            self.call("git.land", dict(candidate=t["candidate"]))
        self.assertEqual(original, delivery.heads(p))
        self.assertEqual("pending", self.c.need("lane_link", t["id"])["state"])
        self.assertFalse(self.c.get("pr", t["candidate"]))

    def test_closed_or_held_root_blocks_a_grandchild_even_if_the_parent_is_current(self):
        import delivery
        import work
        self.setup_lanes()
        root = self.execute(self.propose("dev"))
        qa = self.execute(self.pending(root))
        port = self.pending(qa)
        preview = self.call("lanes.grant", self.permissions(port))
        self.call("ticket.hold", dict(ticket=root["id"], expected=root["rev"], hold=True))
        with self.code("lane_source_closed"):
            self.call("lanes.grant", dict(self.permissions(port), approve=preview["approve"]))
        with self.code("lane_source_closed"):
            self.call("lanes.waive", dict(project="dev", ticket=port["id"], expected=port["rev"], reason="deferred"))
        held = self.c.need("ticket", root["id"])
        self.call("ticket.hold", dict(ticket=root["id"], expected=held["rev"], hold=False))
        grant = self.approve("lanes.grant", **self.permissions(port))
        delivery.withdrawn(self.c, self.c.need("release", root["release"]), None, "rolled back")
        self.assertIn("lane_source_closed", work.blockers(self.c, grant))
        with self.code("lane_source_closed"):
            self.call("lanes.grant", self.permissions(grant))
        self.assertEqual(2, len(self.c.all("release")))

    def test_all_obligations_must_be_recordable_before_landing(self):
        import work
        import delivery
        self.topology()
        self.spec["dev"]["follow"] = ["qa", "live"]
        self.approve("lanes.configure", **self.plan)
        t = self.execute(self.propose("dev"), until="verify")
        p = self.c.need("project", "dev")
        initial = delivery.heads(p)
        submit = work.submit

        def refuse_second(c, args, **kw):
            if args["project"] == "live":
                raise core.Error("cannot_record")
            return submit(c, args, **kw)

        audit = self.call("audit.verify", {})
        with patch.object(work, "submit", side_effect=refuse_second), self.code("cannot_record"):
            self.call("git.land", dict(candidate=t["candidate"]))
        self.assertEqual(audit, self.call("audit.verify", {}))
        self.assertEqual(initial, delivery.heads(p))
        self.assertEqual(1, len(self.c.all("ticket")))
        self.assertFalse(self.c.all("lane_link") or self.c.all("pr"))
        self.call("git.land", dict(candidate=t["candidate"]))
        self.assertEqual(2, len(self.c.all("lane_link")))

    def test_recover_interrupted_landing_with_one_child_without_moving_the_ref_twice(self):
        import delivery
        import lanes
        self.setup_lanes()
        t = self.execute(self.propose("live"), until="verify")
        p = self.c.need("project", "live")
        cid = t["candidate"]
        pins = self.c.need("candidate", cid)["pins"]
        self.assertNotEqual(pins, delivery.heads(p))
        with patch.object(lanes, "record", side_effect=RuntimeError("interruption")), self.assertRaises(RuntimeError):
            self.call("git.land", dict(candidate=cid))
        self.c.db.rollback()
        self.c.lock()
        self.assertEqual(pins, delivery.heads(p))
        self.assertFalse(self.c.all("lane_link"))
        pr = self.c.need("pr", cid)
        self.assertEqual(("landing", ["dev"]), (pr["state"], pr["ports"]))
        lanes.check_restore(self.c, 5, self.c.all("project"))
        with patch.object(delivery, "git", wraps=delivery.git) as calls:
            recovered = self.call("git.land", dict(candidate=cid))
        self.assertFalse(any("update-ref" in call.args for call in calls.call_args_list))
        self.assertEqual(("landed", pr["verified_run"]), (recovered["state"], recovered["verified_run"]))
        self.assertEqual(1, len(self.c.all("lane_link")))
        self.assertEqual(2, len(self.c.all("ticket")))
        self.assertEqual(1, len(self.c.all("attempt")))

    def test_converging_ports_preserve_the_first_landing_intent_across_interruption(self):
        import delivery
        import lanes
        # Both verified siblings retain their worker slots until they land.
        self.call("setup", dict(slots=2))
        self.topology()
        git(self.src, "branch", "stable")
        self.call("project.adopt", dict(id="stable", repos={"src": str(self.src)}, branch="stable",
                                        policy=dict(checks=[fixture.CONTENT], required=[fixture.CONTENT["id"]])))
        self.spec["stable"] = dict(project="stable", branch="stable", checks=[fixture.CONTENT["id"]],
                                   production=True, follow=[])
        self.spec["dev"]["follow"] = ["qa", "live"]
        self.spec["qa"]["follow"] = ["stable"]
        self.spec["live"]["follow"] = ["stable"]
        self.approve("lanes.configure", **self.plan)
        root = self.execute(self.propose("dev"))
        first, second = [self.execute(self.c.need("ticket", key), until="verify")
                         for key in self.c.need("lane_landing", root["id"])["children"]]
        left, right = first["candidate"], second["candidate"]
        with patch.object(lanes, "record", side_effect=RuntimeError("interruption")), self.assertRaises(RuntimeError):
            self.call("git.land", dict(candidate=left))
        self.c.db.rollback()
        self.c.lock()
        self.assertEqual(["stable"], self.c.need("pr", left)["ports"])
        p = self.c.need("project", second["project"])
        before = delivery.heads(p)
        with self.code("lane_landing_pending"):
            self.call("git.land", dict(candidate=right))
        self.assertFalse(self.c.get("pr", right))
        self.assertEqual(before, delivery.heads(p))
        lanes.check_restore(self.c, 5, self.c.all("project"))
        self.assertEqual(["stable"], self.call("git.land", dict(candidate=left))["ports"])
        self.assertEqual([], self.call("git.land", dict(candidate=right))["ports"])
        self.assertCountEqual(["qa", "live", "stable"], [row["lane"] for row in self.c.all("lane_link")])
        self.assertEqual("sync_pending", self.c.need("ticket", root["id"])["state"])
        lanes.check_restore(self.c, 5, self.c.all("project"))

    def test_restore_rejects_deleted_or_unlinked_port_before_installation(self):
        import lanes
        self.setup_lanes()
        root = self.execute(self.propose("live"))
        child = self.pending(root)
        projects = self.c.all("project")
        lanes.check_restore(self.c, 5, projects)
        for kind, key in (("lane_landing", root["id"]), ("lane_link", child["id"]),
                          ("ticket", root["id"]), ("ticket", child["id"])):
            with self.subTest(kind=kind, key=key):
                self.c.db.execute("savepoint damage")
                try:
                    self.c.db.execute("delete from records where kind=? and id=?", (kind, key))
                    with self.code("INCOMPATIBLE"):
                        lanes.check_restore(self.c, 5, projects)
                finally:
                    self.c.db.execute("rollback to damage")
                    self.c.db.execute("release damage")
        # Even a consistent event ledger does not excuse missing links.
        self.c.delete("lane_link", child["id"])
        self.call("audit.verify", {})
        with self.code("INCOMPATIBLE"):
            lanes.check_restore(self.c, 5, projects)

    def test_restore_binds_landed_destinations_to_original_git_receipt(self):
        import lanes
        self.setup_lanes()
        root = self.execute(self.propose("live"))
        child = self.pending(root)
        projects = self.c.all("project")
        landing = self.c.need("lane_landing", root["id"])
        self.assertEqual(["dev"], self.c.need("pr", landing["candidate"])["ports"])
        for damage in ("wrong_key", "closed_early", "lost_destination"):
            with self.subTest(damage=damage):
                self.c.db.execute("savepoint damage")
                try:
                    if damage == "wrong_key":
                        self.c.db.execute("update records set id='moved' where kind='ticket' and id=?",
                                          (child["id"],))
                    else:
                        self.c.put("ticket", root["id"], dict(root, state="completed"))
                        if damage == "lost_destination":
                            # Even if the remaining records agree, Git promised the port.
                            self.c.delete("lane_link", child["id"])
                            self.c.delete("ticket", child["id"])
                            self.c.put("lane_landing", root["id"], dict(landing, children=[]))
                    with self.code("INCOMPATIBLE"):
                        lanes.check_restore(self.c, 5, projects)
                finally:
                    self.c.db.execute("rollback to damage")
                    self.c.db.execute("release damage")
                lanes.check_restore(self.c, 5, projects)

    def test_a_new_verified_edit_cannot_substitute_for_a_port(self):
        self.setup_lanes()
        root = self.propose("live")
        self.execute(root)
        child = self.pending(root)
        import lanes
        wrong = {"src": "diff --git a/change b/change\nnew file mode 100644\n"
                        "--- /dev/null\n+++ b/change\n@@ -0,0 +1 @@\n+other\n"}
        with patch.object(lanes, "patches", return_value=wrong):
            with self.code("lane_change_mismatch"):
                self.execute(child)
        self.assertEqual(1, len(self.c.all("release")))
        self.assertEqual(1, len(self.c.all("lane_landing")))
        self.assertEqual("sync_pending", self.c.need("ticket", root["id"])["state"])


class Readers(fixture.Case):
    def test_reader_checks_both_restore_paths(self):
        import copy
        import json
        import lane_policy
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            from test_factory_updates import SignedFeed
            feed = SignedFeed()
            self.addCleanup(feed.doCleanups)
            feed.setUp()
            feed.probe.return_value = dict(restart=True, scheduler=True, audit=core.digest("test audit"))
        # First upgrade still has an unaware fallback. The second has two
        # supported, signed inventories. A failure pin invalidates that pair.
        feed.feed(1)
        feed.apply()
        previous, _ = feed.feed(2, lanes=True)
        feed.apply()
        older = feed.prefix / "versions" / previous
        with self.code("lane_readers"):
            lane_policy.readers(older)
        active, _ = feed.feed(3, lanes=True)
        data = feed.apply()
        root = feed.prefix / "versions" / active
        self.assertEqual(previous, lane_policy.readers(root)["previous"])
        import fcntl
        with (feed.prefix / ".lock").open("a") as installer:
            fcntl.flock(installer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.code("lane_readers"):
                lane_policy.readers(root, applying=self.c)
            fcntl.flock(installer, fcntl.LOCK_UN)
            lane_policy.readers(root, applying=self.c)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(installer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.c.commit()
            fcntl.flock(installer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = feed.prefix / "install.json"
        for changed in (dict(switch={"target": previous}), dict(previous=None), dict(healthy=previous),
                        dict(pinned=True), dict(failure={"release": previous}), dict(validated=previous),
                        dict(revoked=list(data["keys"])), dict(attestations={})):
            state.write_text(json.dumps(dict(data, **changed)))
            with self.code("lane_readers"):
                lane_policy.readers(root)
        for version in (active, previous):
            proof = data["validation"][version]
            for bad in (None, {}, dict(proof, restart=1), dict(proof, scheduler=False),
                        dict(proof, audit=""), dict(proof, audit=True)):
                changed = copy.deepcopy(data)
                if bad is None:
                    del changed["validation"][version]
                else:
                    changed["validation"][version] = bad
                state.write_text(json.dumps(changed))
                with self.subTest(version=version, proof=bad), self.code("lane_readers"):
                    lane_policy.readers(root)
            changed = copy.deepcopy(data)
            changed["attestations"][version]["signature"] = "00" * 64
            state.write_text(json.dumps(changed))
            with self.code("lane_readers"):
                lane_policy.readers(root)
            state.write_text(json.dumps(data))
            path = feed.prefix / "versions" / version / "engine/work.py"
            installed = path.read_bytes()

            def write(data):
                path.chmod(0o600)
                path.write_bytes(data)
                path.chmod(0o444)

            write(installed + b" ")
            with self.code("lane_readers"):
                lane_policy.readers(root)
            write(installed)
        feed.apply("rollback", failed=active)
        with self.code("lane_readers"):
            lane_policy.readers(older)
