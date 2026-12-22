"""A remote observation can authorize review of a change, never delivery of its base."""

from pathlib import Path
import tempfile
import unittest

from helper import Factory
from test_control import git, patch, repo


class UpstreamReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.source, self.remote = root / "source", root / "upstream.git"
        repo(self.source, {"guide.md": "before\n", "news.md": "initial\n"})
        git(root, "clone", "-q", "--bare", "--no-local", str(self.source), str(self.remote))
        self.f = Factory(root / "home")
        self.adoption = dict(id="shop", repos={"web": str(self.source)}, policy=dict(static_only=True))
        self.project = self.f("project.adopt", **self.adoption)
        self.mirror = self.project["mirrors"]["web"]
        self.binding = dict(project="shop", repo="web", actions=["fetch", "publish"],
                            url=str(self.remote), zero_charge=True)
        self.f("git.connect", id="origin", **self.binding)

    def advance(self, message="upstream"):
        (self.source / "news.md").write_text(message + "\n")
        git(self.source, "commit", "-qam", message)
        git(self.source, "push", "-q", str(self.remote), "HEAD:main")
        return git(self.remote, "rev-parse", "main")

    @staticmethod
    def candidate(f):
        f("ticket.submit", project="shop", id="BUG", title="Edit guide", authorized=True,
          scope=["web/guide.md"], acceptance=["Update guide"],
          verification={"Update guide": {"path": "web/guide.md", "equals": "after\n"}},
          edits=[{"web": patch("guide.md", "before\n", "after\n")}])
        return f("run", ticket="BUG", until="commit")["candidate"]

    def request(self, ticket):
        self.f("release.request", id=ticket, project="shop", expected=self.project["rev"],
               pins={"web": git(self.mirror, "rev-parse", "main")}, authorized=True)

    def test_review_branch_only_keeps_previous_delivery(self):
        f = self.f
        self.request("INITIAL")
        self.assertEqual(f("run", ticket="INITIAL")["state"], "completed")
        previous, = f("release.list", project="shop")
        pin = self.advance()
        f("git.fetch", id="origin", expected=1)
        cid = self.candidate(f)
        push = dict(id="origin", expected=1, candidate=cid)
        self.assertEqual(f.fail("git.publish", **push), "missing")
        self.assertTrue(f("check.plan", ticket="BUG", candidate=cid)["review_only"])
        proof = f("check.run", candidate=cid)
        self.assertTrue(proof["passed"] and proof["plan"]["review_only"])
        self.assertEqual(proof["manifest"]["previous"], previous["id"])
        upstream = proof["manifest"]["reconciliation"]["upstream"]["web"]
        self.assertEqual((upstream["pin"], upstream["ref"], upstream["remote"], upstream["commits"]),
                         (pin, "refs/heads/main", "origin", 1))
        f("git.fetch", id="origin", expected=1)
        self.assertTrue(f("check.run", candidate=cid)["cached"])
        effect = f("git.publish", **push)
        self.assertEqual(effect["receipt"], git(self.remote, "rev-parse", "agent/BUG"))
        self.assertEqual(git(self.remote, "rev-parse", "agent/BUG^"), pin)
        self.assertEqual(effect, f("git.publish", **push))
        for op, extra in [("git.land", {}), ("git.land", {"defer_release": True}), ("release.run", {})]:
            self.assertEqual(f.fail(op, candidate=cid, **extra), "untracked_commit")
        for path in (self.mirror, self.remote):
            self.assertEqual(git(path, "rev-parse", "main"), pin)
        self.assertEqual(f("release.list", project="shop"), [previous])
        self.assertEqual(f("record", kind="deployment", id="shop")["active"], previous["id"])
        self.assertEqual(f("release.readback", release=previous["id"]), previous["receipt"])

    def test_only_controller_fetch_establishes_binding_even_when_head_unchanged(self):
        f = self.f
        self.advance()
        git(self.mirror, "fetch", "-q", str(self.remote), "main:main")
        cid = self.candidate(f)
        self.assertEqual(f.fail("check.plan", ticket="BUG", candidate=cid), "untracked_commit")
        self.assertEqual(f.fail("check.run", candidate=cid), "untracked_commit")
        f("git.fetch", id="origin", expected=1)
        self.assertTrue(f("check.run", candidate=cid)["passed"])
        f("git.connect", id="other", **self.binding)
        self.assertEqual(f.fail("git.publish", id="other", expected=1, candidate=cid), "wrong_upstream")
        f("git.connect", id="origin", expected=1, **self.binding)
        self.assertEqual(f.fail("check.run", candidate=cid), "untracked_commit")
        self.assertEqual(f.fail("git.publish", id="origin", expected=2, candidate=cid), "untracked_commit")
        f("git.fetch", id="origin", expected=2)
        self.assertEqual(f.fail("git.publish", id="origin", expected=2, candidate=cid), "proof_required")
        self.assertFalse(git(self.remote, "for-each-ref", "refs/heads/agent"))

    def test_remote_and_mirror_drift_invalidate_publication(self):
        f = self.f
        self.advance()
        f("git.fetch", id="origin", expected=1)
        cid = self.candidate(f)
        self.assertTrue(f("check.run", candidate=cid)["passed"])
        self.advance("later")
        push = dict(id="origin", expected=1, candidate=cid)
        self.assertEqual(f.fail("git.publish", **push), "stale_base")
        git(self.mirror, "fetch", "-q", str(self.remote), "main:main")
        self.assertEqual(f.fail("check.run", candidate=cid), "untracked_commit")
        f("git.fetch", id="origin", expected=1)
        self.assertEqual(f.fail("git.publish", **push), "untracked_commit")
        self.assertFalse(git(self.remote, "for-each-ref", "refs/heads/agent"))

    def test_archive_review_refuses_external_delivery_or_unmeasured_history(self):
        f = self.f
        pin = self.advance()
        f("git.fetch", id="origin", expected=1)
        self.assertEqual(f.fail("release.history", project="shop", baseline="absent"), "upstream_baseline")
        self.assertEqual(f.fail("release.request", project="shop", pins={"web": pin}, authorized=True,
                                expected=self.project["rev"], history={}), "history_changed")
        for target in (dict(product=True), dict(remote_target={"origin": "https://example.org"}),
                       dict(remote_checks={"origin": "https://example.org"})):
            p = f("record", kind="project", id="shop")
            f("project.policy", project="shop", expected=p["rev"], policy=target)
            self.assertEqual(f.fail("release.history", project="shop", baseline="absent"),
                             "local_archive_only")
        self.assertEqual(f("release.list", project="shop"), [])

    def test_current_pin_cannot_ship_and_project_revision_requires_refetch(self):
        f = self.f
        self.advance()
        f("git.fetch", id="origin", expected=1)
        self.request("CURRENT")
        self.assertEqual(f.fail("run", ticket="CURRENT"), "untracked_commit")
        self.assertEqual(f("release.list", project="shop"), [])
        f("project.policy", project="shop", expected=self.project["rev"],
          policy=dict(static_only=True, source_mib=3))
        cid = self.candidate(f)
        self.assertEqual(f.fail("check.run", candidate=cid), "untracked_commit")
        f("git.fetch", id="origin", expected=1)
        self.assertTrue(f("check.run", candidate=cid)["passed"])

    def test_green_github_checks_do_not_permit_merge(self):
        from unittest import mock
        from test_github_actions import Error, GitHubActions
        import publication

        github = GitHubActions()
        self.addCleanup(github.doCleanups)
        github.setUp()
        c = github.c
        c.call("project.adopt", self.adoption)
        c.put("git_remote", "website", dict(self.binding, github_app="website", enabled=True,
                                            url="https://github.com/team/web.git"))
        invoke = publication.invoke

        # Route only the Git transport to the local bare repo. Keep the real binding and receipt.
        def local(context, remote, *args):
            return invoke(context, self.binding, *(str(self.remote) if arg == remote["url"] else arg for arg in args))

        github.pr["base"]["sha"] = github.branch["commit"]["sha"] = self.advance()
        with mock.patch.object(publication, "invoke", local):
            c.call("git.fetch", dict(id="website", expected=1))
            cid = self.candidate(lambda op, **kw: c.call(op, kw))
            self.assertTrue(c.call("check.run", dict(candidate=cid))["plan"]["review_only"])
            effect = c.call("git.publish", dict(id="website", expected=1, candidate=cid))
        github.pr["head"]["sha"] = github.runs[0]["head_sha"] = effect["receipt"]
        self.assertTrue(github.invoke("checks")["ready"])
        with self.assertRaises(Error) as error:
            github.invoke("merge")
        self.assertEqual(error.exception.code, "untracked_commit")
        self.assertEqual(github.writes, [])

        # A later first PR send must still check the actual upstream ref.
        c.put("route", "website", dict(enabled=True, github_app="website", provider="github",
              target="team/web", project="shop", actions=["pr"]))
        self.advance("after push")
        with mock.patch.object(publication, "invoke", local), self.assertRaises(Error) as error:
            c.call("git.publish", dict(id="website", expected=1, candidate=cid, route="website"))
        self.assertEqual(error.exception.code, "stale_base")
        self.assertEqual(github.writes, [])
