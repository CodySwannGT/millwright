"""Exercise real controller admission, verification and effect recovery against offline GitHub transcripts."""

import copy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT
from test_control import git, repo

sys.path.insert(0, str(ROOT / "engine"))
import delivery
import github_actions as actions
import publication
from core import Context, Error, canonical, digest

PRIVATE = "private issue or review text"


class GitHubActions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.c = c = Context(self.root / "home", "orders", True)
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        self.app = c.put("github_app", "website", dict(enabled=True, project="shop", repo="web",
                         repository="team/web", branch="main", repository_id=17,
                         actions=["issues", "checks", "publish", "merge"]))
        self.issue = dict(number=42, id=812, title="Title", body=PRIVATE, state="open",
                          repository_url="https://api.github.com/repos/team/web", updated_at="2026-06-04T17:18:09Z")
        self.head, self.base = "1" * 40, "2" * 40
        self.pr = dict(number=42, id=813, title="Change", body=PRIVATE, state="open", draft=False, merged=False,
                       mergeable=True, mergeable_state="clean",
                       head=dict(repo=dict(id=17), ref="agent/BUG", sha=self.head),
                       base=dict(repo=dict(id=17), ref="main", sha=self.base))
        self.branch = dict(protected=True, name="main", commit=dict(sha=self.base))
        self.runs = [dict(id=1, name="tests", head_sha=self.head, status="completed", conclusion="success")]
        self.statuses = []
        self.reviews = [dict(id=8, state="APPROVED", user=dict(id=47), body=PRIVATE)]
        self.rules = [dict(type="required_status_checks", parameters=dict(required_status_checks=[dict(context="tests")]))]
        self.writes, self.lose, self.drop, self.needs = [], False, False, {"contents": "write"}
        fixture = patch.object(actions.github_app, "api", side_effect=self.provider)
        fixture.start()
        self.addCleanup(fixture.stop)

    def provider(self, c, app, method, path, permissions, body=None):
        self.assertEqual(app, self.app)
        if method == "GET":
            self.assertEqual(list(permissions.values()), ["read"])
            if path == "/issues/42":
                self.assertEqual(permissions, {"issues": "read"})
                return copy.deepcopy(self.issue)
            if path == "/pulls/42":
                return copy.deepcopy(self.pr)
            if path == "/actions/jobs/58":
                self.assertEqual(permissions, {"actions": "read"})
                return copy.deepcopy(self.job)
            if path == "/branches/main":
                return self.branch
            for suffix, data, field in [
                ("/pulls/42/reviews?", self.reviews, None),
                ("/rules/branches/main?", self.rules, None),
                (f"/commits/{self.pr['head']['sha']}/check-runs?filter=latest&", self.runs, "check_runs"),
                (f"/commits/{self.pr['head']['sha']}/status?", self.statuses, "statuses"),
            ]:
                if path.startswith(suffix + "per_page=100&page="):
                    page = int(path.split("=")[-1])
                    rows = data[(page - 1)*100:page*100]
                    return {field: rows, "total_count": len(data), "sha": self.pr["head"]["sha"]} if field else rows
            self.fail("Unexpected GitHub read")
        self.assertEqual(sum(e["state"] == "uncertain" for e in c.all("github_effect")), 1)
        self.writes.append(body)
        if method == "PATCH":
            self.assertEqual((path, permissions), ("/issues/42", {"issues": "write"}))
            if not self.drop:
                self.issue.update(body)
        else:
            self.assertEqual((method, path, permissions), ("PUT", "/pulls/42/merge", self.needs))
            self.assertEqual(body, dict(sha=self.head, merge_method="merge"))
            if not self.drop:
                self.pr.update(merged=True, state="closed", merge_commit_sha="f"*40)
        if self.lose:
            raise Error("transport_lost")
        return {}

    def invoke(self, op="issue", **kw):
        args = dict({"id": "website", "number": 42}, **kw)
        result = self.c.call("github." + op, args)
        self.assertNotIn(PRIVATE, canonical(result))
        return result

    def verified(self, policy=None):
        # The publication record points to a real source commit and protected check.run evidence.
        c = self.c
        root = self.root / "checkout"
        repo(root, {"guide.md": "before\n"})
        c.call("project.adopt", dict(id="shop", repos={"web": str(root)}, policy=policy or dict(static_only=True)))
        c.call("ticket.submit", dict(id="BUG", project="shop", title="Edit guide", acceptance=["Readable"],
                                     verification={"Readable": {"path": "web/guide.md", "equals": "after\n"}},
                                     scope=["web/guide.md"], authorized=True))
        args = dict(ticket="BUG", attempt=c.call("claim", dict(ticket="BUG"))["id"])
        path = Path(c.call("git.prepare", args)["paths"]["web"])
        (path / "guide.md").write_text("after\n")
        candidate = c.call("git.commit", args)
        proof = c.call("check.run", dict(candidate=candidate["id"]))
        self.assertTrue(proof["passed"], (proof.get("reason"), proof.get("message")))
        self.head = self.runs[0]["head_sha"] = self.pr["head"]["sha"] = candidate["pins"]["web"]
        self.branch["commit"]["sha"] = self.pr["base"]["sha"] = candidate["bases"]["web"]
        remote = c.put("git_remote", "website", dict(project="shop", repo="web", actions=["publish"],
                       github_app="website", enabled=True,
                       url="https://github.com/team/web.git"))
        ref = "refs/heads/agent/BUG"
        key = digest([c.instance, remote["id"], remote["rev"], ref, self.head])
        self.effect = c.put("git_effect", key, dict(remote=remote["id"], state="confirmed", ref=ref,
                            ticket="BUG", sha=self.head, receipt=self.head, proof=proof["run"],
                            candidate=candidate["id"]))

    def test_issue_reconciliation_and_edited_source(self):
        changes = dict(title="Copy update", body="two\nlines", state="closed")
        proposal = self.invoke(changes=changes)
        args = dict(changes=changes, approve=proposal["plan_sha256"])
        self.issue["body"] = "changed concurrently"
        with self.assertRaisesRegex(Error, "approval"):
            self.invoke(**args)
        self.assertEqual(self.writes, [])
        args["approve"] = self.invoke(changes=changes)["plan_sha256"]
        self.lose = True
        with self.assertRaisesRegex(Error, "transport_lost"):
            self.invoke(**args)
        receipt = self.invoke(**args)
        self.assertEqual(receipt["receipt"]["issue_state"], "closed")
        self.assertEqual(self.invoke(**args), receipt)
        self.assertEqual(self.writes, [changes])
        self.assertEqual(self.c.all("ticket"), [])
        self.lose = False
        desired = dict(state="open")
        self.invoke(changes=desired, approve=self.invoke(changes=desired)["plan_sha256"])
        self.assertEqual(self.issue["state"], "open")
        self.assertEqual(self.issue["body"], "two\nlines")

    def test_refuse_foreign_items_and_untrusted_arguments(self):
        for changes in ({"state": "deleted"}, {"assignees": []}, {}, {"title": " "}, {"body": "password=example"}):
            with self.assertRaises(Error):
                self.invoke(changes=changes)
        self.issue["pull_request"] = {}
        with self.assertRaisesRegex(Error, "github_target"):
            self.invoke(changes=dict(state="closed"))
        for number in (-1, True, "42", "42/merge"):
            with self.assertRaises(Error):
                self.invoke("checks", number=number)
        self.c.role = "worker"
        with self.assertRaisesRegex(Error, "denied"):
            self.invoke("checks")
        self.assertEqual(self.writes, [])

    def test_pagination_protection_and_reviews(self):
        self.runs += [dict(self.runs[0], id=i) for i in range(2, 101)]
        self.runs.append(dict(self.runs[0], id=101, name="more", status="queued", conclusion=None))
        self.assertEqual(self.invoke("checks")["blocked"], ["more"])
        self.runs[-1].update(id=1)
        with self.assertRaisesRegex(Error, "github_incomplete"):
            self.invoke("checks")
        self.runs[-1].update(id=101, status="completed", conclusion="failure")
        with self.assertRaisesRegex(Error, "not_ready"):
            self.invoke("merge")
        self.runs.pop()
        self.reviews.append(dict(self.reviews[0], id=12, state="CHANGES_REQUESTED"))
        self.assertFalse(self.invoke("checks")["ready"])
        self.reviews.append(dict(self.reviews[0], id=13))
        self.assertTrue(self.invoke("checks")["ready"])
        self.statuses.append(dict(id=8, context="security", state="pending"))
        self.assertFalse(self.invoke("checks")["ready"])
        self.statuses[0]["state"] = "failure"
        self.assertEqual(self.invoke("checks")["blocked"], ["security"])
        self.statuses[0]["state"] = "success"
        self.rules[0]["parameters"]["required_status_checks"].append(dict(context="security"))
        self.assertTrue(self.invoke("checks")["ready"])
        self.rules[0]["parameters"]["required_status_checks"][-1]["integration_id"] = 88
        self.assertEqual(self.invoke("checks")["missing"], ["security"])
        self.statuses.clear()
        self.assertEqual(self.invoke("checks")["missing"], ["security"])
        self.rules.clear()
        self.branch["protected"] = False
        self.assertFalse(self.invoke("checks")["ready"])
        self.assertEqual(self.writes, [])

    def test_optional_green_cannot_replace_the_only_required_check(self):
        self.runs.append(dict(self.runs[0], id=2, name="message delivered"))
        self.statuses.append(dict(id=7, context="preview", state="success"))
        for conclusion in ("skipped", "neutral"):
            self.runs[0]["conclusion"] = conclusion
            report = self.invoke("checks")
            self.assertFalse(report["ready"])
            self.assertFalse(report["positive"])
            self.assertEqual(report[conclusion], ["tests"])
            with self.assertRaisesRegex(Error, "not_ready"):
                self.invoke("merge")
        self.rules.clear()
        self.assertTrue(self.invoke("checks")["ready"])
        self.assertEqual(self.writes, [])

    def test_independent_success_is_bound_to_the_controller_and_provider(self):
        self.verified()
        self.app = self.c.put("github_app", "website", dict(self.app, required_success={"review": 29}))
        self.rules[0]["parameters"]["required_status_checks"].append(dict(context="review", integration_id=29))
        job = dict(self.runs[0], id=3, name="review", app={"id": 29}, conclusion="skipped",
                   output={"summary": PRIVATE})
        self.runs += [job, dict(job, id=4, app={"id": 30}, conclusion="success")]
        self.statuses.append(dict(id=5, context="review", state="success"))
        for verdict in ("skipped", "neutral"):
            job["conclusion"] = verdict
            view = self.invoke("checks")
            self.assertFalse(view["ready"])
            self.assertTrue(view["positive"])
            self.assertEqual(view["unproven"], ["review"])
            self.assertEqual(view[verdict], ["review"])
            with self.assertRaisesRegex(Error, "not_ready"):
                self.invoke("merge")
        job["conclusion"] = "success"
        self.assertEqual(self.invoke("checks")["unproven"], [])
        key = self.invoke("merge")["plan_sha256"]
        self.runs.append(dict(job, id=6))
        self.assertFalse(self.invoke("checks")["ready"])
        self.runs.pop()
        job["conclusion"] = "skipped"
        with self.assertRaisesRegex(Error, "not_ready"):
            self.invoke("merge", approve=key)
        self.rules.clear()
        self.runs.remove(job)
        self.assertEqual(self.invoke("checks")["unproven"], ["review"])
        self.assertEqual(self.writes, [])

    def require_step(self):
        self.app = self.c.put("github_app", "website", dict(self.app, required_success={"tests": 29},
                              required_steps={"tests": ["Run tests", "Compare output"]}))
        url = "https://github.com/team/web/actions/runs/15/job/58"
        self.runs[0].update(app={"id": 29, "slug": "github-actions"}, details_url=url)
        self.job = dict(id=58, run_id=15, run_attempt=2, name="tests", html_url=url,
                        check_run_url="https://api.github.com/repos/team/web/check-runs/1",
                        head_sha=self.head, status="completed", conclusion="success",
                        steps=[dict(name=name, status="completed", conclusion="success", number=i)
                               for i, name in enumerate(["Run tests", "Compare output", PRIVATE], 1)])

    def test_job_success_does_not_prove_a_required_step(self):
        self.verified()
        self.require_step()
        ready = self.invoke("checks")
        self.assertTrue(ready["ready"])
        review = self.invoke("merge")["plan_sha256"]
        original = self.job["steps"]
        for changed in [original[:1], original + [dict(original[1], number=9)],
                        [dict(original[0], number=2), *original[1:]],
                        *[[dict(original[0], conclusion=x), *original[1:]] for x in ("skipped","failure","neutral")],
                        [dict(original[0], status="queued"), *original[1:]]]:
            self.job["steps"] = changed
            with self.subTest(steps=changed):
                held = self.invoke("checks")
                self.assertFalse(held["ready"])
                self.assertEqual(held["unproven"], ["tests"])
                with self.assertRaisesRegex(Error, "not_ready"):
                    self.invoke("merge", approve=review)
        self.job["steps"] = original
        self.job["run_attempt"] += 1
        self.assertNotEqual(self.invoke("checks")["checks_sha256"], ready["checks_sha256"])
        with self.assertRaisesRegex(Error, "github_approval"):
            self.invoke("merge", approve=review)
        self.assertFalse(self.writes)

    def test_step_rechecked_on_final_read_with_no_upstream_baseline(self):
        self.verified()
        self.require_step()
        approval = self.invoke("merge")["plan_sha256"]

        def provider(*args, **kwargs):
            response = self.provider(*args, **kwargs)
            if args[3] == "/actions/jobs/58" and self.c.all("github_effect"):
                response["steps"][0]["conclusion"] = "skipped"
            return response

        with patch.object(actions.github_app, "api", side_effect=provider):
            with self.assertRaisesRegex(Error, "github_changed"):
                self.invoke("merge", approve=approval)
        self.assertFalse(self.writes)

    def test_job_must_belong_to_the_check(self):
        self.require_step()
        good = copy.deepcopy(self.job)
        for key, value in {"html_url": "https://github.com/elsewhere", "run_id": 9, "run_attempt": True,
                           "check_run_url": "https://api.github.com/repos/team/web/check-runs/2",
                           "name": "other", "id": 8, "head_sha": self.base, "status": "queued",
                           "conclusion": "neutral", "steps": None}.items():
            self.job = dict(good, **{key: value})
            with self.subTest(key=key):
                self.assertFalse(self.invoke("checks")["ready"])
        self.job = good
        self.runs[0]["details_url"] = "https://github.com/another/web/actions/runs/15/job/58"
        self.assertFalse(self.invoke("checks")["ready"])
        self.runs[0]["details_url"] = good["html_url"]
        with patch.object(actions, "job_proof", side_effect=Error("http_403")):
            with self.assertRaisesRegex(Error, "http_403"):
                self.invoke("merge")
        self.runs.append(dict(self.runs[0], id=4))
        self.assertFalse(self.invoke("checks")["ready"])
        self.assertFalse(self.writes)

    def test_classic_qualification_and_untrusted_check_metadata(self):
        self.branch["protection"] = {"required_status_checks": {
            "contexts": ["tests"], "checks": [{"context": "tests", "app_id": 1}]}}
        self.runs[0].update(app={"id": 1}, conclusion="skipped")
        self.runs.append(dict(self.runs[0], id=2, app={"id": 2}, conclusion="success"))
        self.statuses.append(dict(id=3, context="tests", state="success"))
        self.assertFalse(self.invoke("checks")["positive"])
        self.runs[0].update(app={"id": True}, conclusion="success")
        with self.assertRaisesRegex(Error, "github_check_source"):
            self.invoke("checks")
        self.runs[0].update(app={"id": 1})
        self.runs.append(dict(self.runs[0], id=4, name="sk-scan", conclusion="skipped"))
        result = self.invoke("checks")
        self.assertTrue(result["ready"])
        self.assertNotIn("sk-scan", str(result))
        self.assertIn("redacted", result["skipped"][0])
        self.assertFalse(self.writes)

    def test_a_real_required_success_can_coexist_with_optional_coverage(self):
        self.runs.append(dict(self.runs[0], id=2, name="optional", conclusion="skipped"))
        self.runs[0].update(app={"id": 9})
        report = self.invoke("checks")
        self.assertTrue(report["ready"])
        self.assertEqual(report["skipped"], ["optional"])
        self.runs[0]["app"]["id"] = 12
        self.assertNotEqual(report["checks_sha256"], self.invoke("checks")["checks_sha256"])
        self.runs[0].update(name="different")
        self.statuses.append(dict(id=9, context="tests", state="success"))
        self.assertTrue(self.invoke("checks")["ready"])
        self.assertFalse(self.writes)

    def test_label_and_source_restrictions(self):
        self.app = self.c.put("github_app", "website", dict(self.app, label="selected"))
        self.issue["labels"] = [dict(name="operations")]
        with self.assertRaisesRegex(Error, "label"):
            self.invoke(changes={"state": "closed"})
        self.issue["labels"].append(dict(name="Selected"))
        self.assertTrue(self.invoke(changes={"state": "closed"})["plan_sha256"])
        self.rules[0]["parameters"]["required_status_checks"][0]["integration_id"] = 44
        self.runs[0].update(app={"id": 45})
        self.assertEqual(self.invoke("checks")["missing"], ["tests"])
        self.runs[0].update(app={"id": 44})
        self.assertTrue(self.invoke("checks")["ready"])
        self.rules.append(dict(type="pull_request", parameters=dict(required_approving_review_count=2)))
        self.assertFalse(self.invoke("checks")["ready"])
        self.assertFalse(self.writes)

    def test_reconnected_merge_readback_needs_approved_identity_and_exact_head(self):
        self.app = self.c.put("github_app", "website", dict(self.app, github=dict(app_id=31, installation_id=34)))
        self.verified()
        approved = self.invoke("merge")["plan_sha256"]
        self.lose = True
        with self.assertRaisesRegex(Error, "transport_lost"):
            self.invoke("merge", approve=approved)
        args = dict(kind="github_effect", effect=approved)
        self.app = self.c.put("github_app", "website", dict(self.app, enabled=False))
        with self.assertRaisesRegex(Error, "publication_disabled"):
            self.c.call("effects.reconcile", args)
        self.app = self.c.put("github_app", "website", dict(self.app, enabled=True, actions=["checks"]))
        with self.assertRaisesRegex(Error, "effect_conflict"):
            self.c.call("effects.reconcile", dict(args, method="squash"))
        with patch.dict(self.pr["head"], sha="a"*40), self.assertRaisesRegex(Error, "github_uncertain"):
            self.c.call("effects.reconcile", args)
        with patch.dict(self.pr, merged=False), self.assertRaisesRegex(Error, "github_uncertain"):
            self.c.call("effects.reconcile", args)
        confirmed = self.c.call("effects.reconcile", args)
        self.assertEqual(confirmed["receipt"]["commit"], "f"*40)
        self.assertEqual(self.c.call("effects.reconcile", args), confirmed)
        self.assertEqual(self.writes, [dict(sha=self.head, merge_method="merge")])

    def test_green_github_checks_and_approval_do_not_prove_review_coverage(self):
        self.verified(dict(static_only=True, required=["millwright.code-review"],
                           code_review=dict(providers=["codex"], effort="high")))
        self.assertTrue(self.invoke("checks")["ready"])
        with self.assertRaises(Error) as caught:
            self.invoke("merge")
        self.assertEqual(caught.exception.code, "code_review_required")
        self.assertFalse(self.writes)

    def test_merge_rechecks_head_authority_and_recovers_lost_reply_once(self):
        self.verified()
        approved = self.invoke("merge")["plan_sha256"]
        self.pr["body"] = "close #3"
        with self.assertRaisesRegex(Error, "approval"):
            self.invoke("merge", approve=approved)
        self.pr["body"] = PRIVATE
        self.pr["draft"] = True
        with self.assertRaisesRegex(Error, "not_ready"):
            self.invoke("merge", approve=approved)
        self.pr["draft"] = False
        self.pr["head"]["repo"]["id"] = 999
        with self.assertRaisesRegex(Error, "target"):
            self.invoke("merge", approve=approved)
        self.pr["head"]["repo"]["id"] = 17
        self.runs[0]["id"] += 1
        with self.assertRaisesRegex(Error, "approval"):
            self.invoke("merge", approve=approved)
        self.runs[0]["id"] -= 1
        self.assertFalse(self.writes)
        self.lose = True
        with self.assertRaisesRegex(Error, "transport_lost"):
            self.invoke("merge", approve=approved)
        receipt = self.invoke("merge", approve=approved)
        self.assertEqual(receipt["receipt"]["commit"], "f" * 40)
        self.assertEqual(receipt, self.invoke("merge", approve=approved))
        self.assertEqual(len(self.writes), 1)

    def test_a_change_to_the_pipeline_merges_only_while_the_owner_allows_it(self):
        self.verified()
        files = [".github/workflows/ci.yml"]
        cand = self.c.need("candidate", self.effect["candidate"])
        self.c.put("candidate", cand["id"], dict(cand, changed=dict(web=files)), cand["rev"])
        with patch.object(delivery, "preflight", return_value=(self.c.need("ticket", "BUG"), self.c.need("project", "shop"), None, {}, None, None)), \
                patch.object(delivery, "report", return_value=dict(run=self.effect["proof"])):
            with self.assertRaisesRegex(Error, "pipeline_closed"):  # Nobody allowed it here.
                self.invoke("merge")
            with patch.object(publication, "right", return_value=dict(workflows="write")):
                plan = self.invoke("merge")
                self.assertEqual(plan["action"]["pipeline"], files, "Whoever approves the merge sees it.")
            with self.assertRaisesRegex(Error, "pipeline_closed"):  # Turned off in between.
                self.invoke("merge", approve=plan["plan_sha256"])
            self.assertEqual(self.writes, [])
            self.needs = dict(contents="write", workflows="write")
            with patch.object(publication, "right", return_value=dict(workflows="write")):
                self.assertEqual(self.invoke("merge", approve=plan["plan_sha256"])["state"], "confirmed")

    def test_a_change_that_was_checked_again_merges_with_the_later_check(self):
        self.verified()
        c, first, bare, run = self.c, self.effect["proof"], self.root / "web.git", publication.invoke
        mirror = c.need("project", "shop")["mirrors"]["web"]
        git(self.root, "init", "-q", "--bare", str(bare))
        git(mirror, "push", "-q", str(bare), self.pr["base"]["sha"] + ":refs/heads/main", self.head + ":refs/heads/agent/BUG")
        c.put("git_effect", self.effect["id"], dict(self.effect, prior=""))
        approved = self.invoke("merge")["plan_sha256"]
        later = c.call("check.run", dict(candidate=self.effect["candidate"], fresh=True))
        self.assertTrue(later["passed"] and later["run"] != first)
        for args in ({}, dict(approve=approved)):
            with self.assertRaises(Error) as e:
                self.invoke("merge", **args)
            self.assertEqual(e.exception.code, "proof_required")
            self.assertIn("git.publish", e.exception.next)

        def local(c, remote, *args):
            return run(c, dict(project="shop", repo="web"), *(str(bare) if arg == remote["url"] else arg for arg in args))

        with patch.object(publication, "invoke", local):
            push = c.call("git.publish", dict(id="website", expected=1, candidate=self.effect["candidate"]))
        self.assertEqual((push["state"], push["proof"], push["earlier_proofs"]), ("confirmed", later["run"], [first]))
        # What was approved with the first check is not approved with the later one.
        with self.assertRaisesRegex(Error, "github_approval"):
            self.invoke("merge", approve=approved)
        self.assertEqual(self.writes, [])
        plan = self.invoke("merge")
        self.assertEqual(plan["action"]["proof"], later["run"])
        merged = self.invoke("merge", approve=plan["plan_sha256"])
        self.assertEqual((merged["state"], merged["receipt"]["commit"]), ("confirmed", "f" * 40))
        self.assertEqual(self.writes, [dict(sha=self.head, merge_method="merge")])

    def test_held_ticket_unverified_or_manually_replaced_source_cannot_merge(self):
        self.verified()
        plan = self.invoke("merge")
        ticket = self.c.need("ticket", "BUG")
        self.c.put("ticket", "BUG", dict(ticket, hold=True))
        with self.assertRaisesRegex(Error, "ineligible"):
            self.invoke("merge", approve=plan["plan_sha256"])
        self.c.put("ticket", "BUG", ticket)
        self.runs[0]["head_sha"] = self.pr["head"]["sha"] = "3"*40
        with self.assertRaises(Error):
            self.invoke("merge")
        self.runs[0]["head_sha"] = self.pr["head"]["sha"] = self.head
        self.c.put("git_effect", self.effect["id"], dict(self.effect, proof="other"))
        with self.assertRaisesRegex(Error, "proof_required"):
            self.invoke("merge")
        self.assertEqual(self.writes, [])

    def test_disabled_merge_and_untrusted_input(self):
        self.app = self.c.put("github_app", "website", dict(self.app, actions=["checks"]))
        self.assertTrue(self.invoke("checks")["ready"])
        with self.assertRaisesRegex(Error, "denied"):
            self.invoke("merge")
        self.app = self.c.put("github_app", "website", dict(self.app, enabled=False))
        with self.assertRaisesRegex(Error, "denied"):
            self.invoke("checks")
        self.assertFalse(self.writes)

    def test_uncertain_write_is_never_repeated(self):
        changes = dict(state="closed")
        self.drop = True
        approval = self.invoke(changes=changes)["plan_sha256"]
        for _ in range(2):
            with self.assertRaisesRegex(Error, "uncertain"):
                self.invoke(changes=changes, approve=approval)
        self.assertEqual(self.writes, [changes])
