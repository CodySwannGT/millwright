"""Offline HTTP transcript tests. Never call gh or load its configuration."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
from factory_common import Invalid, encode, sha
import enroll_github as github
import enroll_placement as placement

LEAK = "never-print-this-field"
ACTOR = dict(login="Builder", id=10, type="User", email=LEAK)
ORG = dict(login="Forge", id=21, owned_private_repos=3)
MEMBER = dict(organization=ORG, role="admin", state="active")
MISSING = dict(message="Not Found")


def repository(owner=ACTOR, **changes):
    return dict(dict(name="Garden", full_name=owner["login"] + "/Garden", id=41, private=True, visibility="private",
                     default_branch="trunk", owner=owner, archived=False, disabled=False, description=LEAK), **changes)


class GithubEnrollment(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.events, self.posts = [], []
        runner = patch.object(github.subprocess, "run", side_effect=self.reply)
        runner.start()
        self.addCleanup(runner.stop)

    def tearDown(self):
        self.assertEqual(self.events, [])
        for f in self.path.rglob("*.json"):
            self.assertNotIn(LEAK, f.read_text())
            self.assertEqual(f.stat().st_mode & 0o077, 0)

    def expect(self, endpoint, data, *, status=200, scopes="repo, read:org", sso=False):
        self.events.append((endpoint, data, status, scopes, sso))

    def reply(self, args, *, input, env, capture_output, cwd, timeout):
        endpoint, data, status, scopes, sso = self.events.pop(0)
        method = "POST" if input else "GET"
        self.assertEqual(args, ["gh", "api", "--hostname", "github.com", "--include", "--method", method,
                               "-H", "Accept: application/vnd.github+json", endpoint]
                         + (["--input", "-"] if input else []))
        self.assertEqual((capture_output, cwd, env["GH_PROMPT_DISABLED"]), (True, "/", "1"))
        if input:
            self.posts.append(json.loads(input))
        if isinstance(data, Exception):
            raise data
        h = f"HTTP/2.0 {status} Reply\nX-Oauth-Scopes: {scopes}\r\nX-Private: {LEAK}\r\n"
        if sso:
            h += "X-GitHub-SSO: required\r\n"
        body = (h + "\r\n").encode() + encode(data)
        return subprocess.CompletedProcess(args, int(status >= 400), body, LEAK.encode())

    def test_read_branch_rules_binds_the_repo_and_preserves_only_digests(self):
        import enroll
        base = "repos/Builder/Garden"
        path = "?per_page=100&page=1"
        branches = [dict(name="trunk", commit=dict(sha="b" * 40), protected=True),
                    dict(name="release/one", commit=dict(sha="c" * 40), protected=False)]

        def compare(count):
            self.expect(base, repository())
            self.expect(base + "/branches" + path, branches)
            self.expect(base + "/rules/branches/trunk" + path,
                        [dict(type="pull_request", parameters=dict(required_approving_review_count=count), note=LEAK)])
            self.expect(base + "/branches/trunk/protection", dict(url="https://example.test", enforce_admins=True))
            self.expect(base + "/rules/branches/release%2Fone" + path, [])
            self.expect(base, repository())
            self.expect(base + "/branches" + path, branches)
            with patch.object(sys, "argv", ["enroll", "--branch-rules", "src=Builder/Garden"]), \
                    patch.object(enroll, "directory", side_effect=AssertionError("read-only")):
                return enroll.enroll(enroll.parse())

        before, after = compare(1), compare(2)
        self.assertFalse(self.posts)
        self.assertEqual("trunk", before["rules"]["src"]["default"])
        self.assertEqual("b" * 40, before["heads"]["trunk"])
        self.assertFalse(before["authorized"])
        self.assertNotIn(LEAK, str(before))
        one = before["rules"]["src"]["branches"]
        two = after["rules"]["src"]["branches"]
        self.assertNotEqual(one["trunk"], two["trunk"])
        self.assertEqual(one["release/one"], two["release/one"])
        self.assertFalse(one["release/one"]["protected"])

    def test_rule_reader_refuses_missing_or_inconsistent_evidence(self):
        base = "repos/Builder/Garden"
        path = "?per_page=100&page=1"
        item = dict(name="trunk", protected=True, commit=dict(sha="b" * 40))
        for changed in (dict(item, protected=1), dict(item, commit={}), dict(item, name="trunk//other")):
            self.expect(base, repository())
            self.expect(base + "/branches" + path, [changed])
            with self.assertRaises(Invalid):
                github.branch_rules("Builder/Garden")
        for status in (404, 403, 200):
            self.expect(base, repository())
            self.expect(base + "/branches" + path, [item])
            self.expect(base + "/rules/branches/trunk" + path, [])
            self.expect(base + "/branches/trunk/protection", dict(message=LEAK), status=status)
            with self.assertRaises(Invalid):
                github.branch_rules("Builder/Garden")
        branch = dict(item, protected=False)
        self.expect(base, repository())
        self.expect(base + "/branches" + path, [branch])
        self.expect(base + "/rules/branches/trunk" + path, [])
        self.expect(base, repository())
        self.expect(base + "/branches" + path, [dict(branch, commit=dict(sha="c" * 40))])
        with self.assertRaisesRegex(Invalid, "github_inventory_changed"):
            github.branch_rules("Builder/Garden")
        self.assertFalse(self.posts)

    def test_branch_rule_pagination_is_bounded_and_uses_only_the_fixed_endpoint(self):
        path = "repos/Builder/Garden/branches"
        first = ([dict(name="main")], {"link": '<https://example.test/private>; rel="next"'})
        last = ([dict(name="other")], {"link": '<https://example.test/private>; rel="prev"'})
        with patch.object(github, "_api", side_effect=[first, last]) as api:
            self.assertEqual(first[0] + last[0], github._pages(path))
            self.assertEqual([item.args[0] for item in api.call_args_list],
                             [f"{path}?per_page=100&page={i}" for i in (1, 2)])
        with patch.object(github, "_api", return_value=first), self.assertRaises(Invalid):
            github._pages(path)

    def personal(self):
        self.expect("user", ACTOR)
        self.expect("repos/Builder/Garden", MISSING, status=404)

    def org(self):
        self.expect("user", ACTOR)
        self.expect("user/memberships/orgs/Forge", MEMBER)
        self.expect("orgs/Forge", ORG)
        self.expect("repos/Forge/Garden", MISSING, status=404)

    def create(self, approve=None, repo="Builder/Garden", seed=True):
        return github.create(self.path, repo, requested=True, approve=approve, auto_init=seed)

    def test_existing_read_minimal_and_no_mutation_on_failure(self):
        self.expect("repos/builder/Garden", repository(private=False, visibility="public",
                                                      default_branch="stable/v2"), scopes="")
        self.assertEqual(github.resolve("builder/Garden"), dict(repo="Builder/Garden", branch="stable/v2",
                         private=False, id=41, url="https://github.com/Builder/Garden.git"))
        for update in (dict(archived=True), dict(disabled=True), dict(id=True), dict(full_name="Other/Garden"),
                       dict(owner=ORG), dict(owner=dict(ACTOR, disabled=True)), dict(default_branch="../main"),
                       dict(private=None)):
            self.expect("repos/Builder/Garden", repository(**update))
            with self.assertRaises(Invalid):
                github.resolve("Builder/Garden")
        for status in (401, 403, 404, 503):
            self.expect("repos/Builder/Garden", MISSING, status=status)
            with self.assertRaises(Invalid):
                github.resolve("Builder/Garden")
        for invalid in ("bad", "a/..", "a/b.git", "a/x/y", "a/b?cached", "-a/b", "a/b\n", "https://other/x/y"):
            with self.assertRaises(Invalid):
                github.resolve(invalid)
            with self.assertRaises(Invalid):
                self.create(repo=invalid)
        self.assertEqual(self.posts, [])

    def test_ambiguous_absence_inactive_org_or_unverified_account_refused(self):
        for user, scopes in ((ACTOR, ""), (ACTOR, "public_repo, read:org"), (dict(ACTOR, disabled=True), "repo")):
            self.expect("user", user, scopes=scopes)
            with self.assertRaises(Invalid):
                self.create()
        self.expect("user", ACTOR)
        self.expect("user/memberships/orgs/Forge", dict(MEMBER, role="member"))
        with self.assertRaisesRegex(Invalid, "github_org_owner_required"):
            self.create(repo="Forge/Garden")
        self.expect("user", ACTOR)
        self.expect("user/memberships/orgs/Forge", MEMBER)
        self.expect("orgs/Forge", dict(ORG, disabled=True))
        with self.assertRaises(Invalid):
            self.create(repo="Forge/Garden")
        for data, status, sso in ((dict(message=LEAK),404,False), (MISSING,404,True),
                                  (MISSING,403,False), (repository(),200,False)):
            self.expect("user", ACTOR)
            self.expect("repos/Builder/Garden", data, status=status, sso=sso)
            with self.assertRaises(Invalid) as ctx:
                self.create()
            self.assertNotIn(LEAK, str(ctx.exception))
        self.assertEqual(self.posts, [])

    def test_approval_scope_and_race(self):
        with self.assertRaisesRegex(Invalid, "explicit_private_creation_required"):
            github.create(self.path, "Builder/Garden")
        with self.assertRaisesRegex(Invalid, "approval_mismatch"):
            self.create("0"*64)
        self.personal()
        p = self.create()
        digest = p.pop("plan_sha256")
        self.assertEqual(digest, sha(encode(p)))
        self.assertNotIn(LEAK, json.dumps(p))
        for args in ((digest, "Builder/Other"), (digest, "Builder/Garden", False), ("0"*64,)):
            with self.assertRaisesRegex(Invalid, "approval_mismatch"):
                self.create(*args)
        self.expect("user", ACTOR)
        self.expect("repos/Builder/Garden", repository())
        with self.assertRaisesRegex(Invalid, "github_repository_exists"):
            self.create(digest)
        self.personal()
        self.expect("user", dict(ACTOR, id=11))
        with self.assertRaisesRegex(Invalid, "github_actor_changed"):
            self.create(digest)
        self.assertEqual(self.posts, [])

    def test_org_private_only_and_replay_requires_same_id(self):
        name = "Forge/Garden"
        self.org()
        digest = self.create(repo=name)["plan_sha256"]
        self.org()
        self.expect("user", ACTOR)
        self.expect("orgs/Forge/repos", repository(ORG), status=201)
        self.expect("repos/Forge/Garden", repository(ORG))
        result = self.create(digest, name)
        self.assertEqual(result, dict(repo=name, private=True, id=41, branch="trunk",
                                     url="https://github.com/Forge/Garden.git"))
        self.expect("user", ACTOR)
        self.expect("repos/Forge/Garden", repository(ORG))
        self.assertEqual(result, self.create(digest, name))
        self.expect("user", ACTOR)
        self.expect("repos/Forge/Garden", repository(ORG, id=52))
        with self.assertRaisesRegex(Invalid, "github_repository_changed"):
            self.create(digest, name)
        self.assertEqual(self.posts, [dict(name="Garden", private=True, auto_init=True)])

    def test_unknown_post_cannot_adopt_an_existing_name(self):
        self.personal()
        digest = self.create()["plan_sha256"]
        self.personal()
        self.expect("user", ACTOR)
        self.expect("user/repos", subprocess.TimeoutExpired(LEAK, 30))
        with self.assertRaisesRegex(Invalid, "github_creation_unknown_check_github"):
            self.create(digest)
        with self.assertRaisesRegex(Invalid, "github_creation_unknown_check_github"):
            self.create()
        self.personal()
        with self.assertRaisesRegex(Invalid, "github_creation_unknown_check_github"):
            self.create(digest)
        self.expect("user", ACTOR)
        self.expect("repos/Builder/Garden", repository())
        with self.assertRaisesRegex(Invalid, "github_creation_unconfirmed_repository_exists"):
            self.create(digest)
        self.assertEqual(len(self.posts), 1)

    def test_unexpected_public_result_never_accepted(self):
        self.personal()
        digest = self.create()["plan_sha256"]
        self.personal()
        self.expect("user", ACTOR)
        self.expect("user/repos", repository(private=False, visibility="public"), status=201)
        with self.assertRaisesRegex(Invalid, "github_creation_unknown_check_github"):
            self.create(digest)
        self.assertEqual(self.posts, [dict(name="Garden", private=True, auto_init=True)])
        self.assertTrue(next((self.path / ".github-enroll").glob("*.json")).is_file())

    def test_lost_readback_recovers_without_post_and_rejects_public(self):
        self.personal()
        digest = self.create(seed=False)["plan_sha256"]
        self.personal()
        self.expect("user", ACTOR)
        self.expect("user/repos", repository(), status=201)
        self.expect("repos/Builder/Garden", MISSING, status=404)
        with self.assertRaises(Invalid):
            self.create(digest, seed=False)
        self.expect("user", ACTOR)
        self.expect("repos/Builder/Garden", repository(visibility="internal"))
        with self.assertRaisesRegex(Invalid, "github_private_repository_required"):
            self.create(digest, seed=False)
        self.expect("user", ACTOR)
        self.expect("repos/Builder/Garden", repository())
        self.assertEqual(self.create(digest, seed=False)["id"], 41)
        self.assertEqual(self.posts, [dict(name="Garden", private=True, auto_init=False)])

    def access(self, repo, *ids, **reply):
        self.expect(f"repos/{repo}/collaborators?affiliation=all&per_page=100",
                    [dict(id=i, login=LEAK, type="User") for i in ids], **reply)

    def advise(self, *others, repo="Forge/Benefits", private=True):
        mine = dict(benefits=dict(repo=repo, private=private, url="https://github.com/" + repo + ".git"))
        here = {f"p{n}": [r and dict(repo=r, private=True) for r in repos] for n, repos in enumerate(others)}
        result = placement.advise("benefits", mine, here)
        self.assertNotIn(LEAK, json.dumps(result))
        self.assertEqual(result["question"], "May everyone who runs this factory see everything in benefits?")
        self.assertEqual(result["already_here"], sorted(here))
        return result["suggestion"], " ".join(result["why"])

    def test_another_owner_suggests_its_own_factory_without_reading_who_has_access(self):
        suggestion, why = self.advise(["Acme/Portal"], ["acme/Shop", None])
        self.assertEqual(suggestion, "own_factory")
        self.assertIn("belongs to Forge", why)
        self.assertEqual(self.advise()[0], "here")

    def test_the_same_people_fit_in_one_factory(self):
        self.access("Forge/Benefits", 1, 2)
        self.access("Forge/Web", 1)
        self.access("Forge/Api", 2)
        self.access("forge/Portal", 2, 1)
        self.assertEqual(self.advise(["Forge/Web", "Forge/Api"], ["forge/Portal"])[0], "here")

    def test_people_with_different_access_are_counted_and_never_named(self):
        self.access("Forge/Benefits", 1, 2)
        self.access("Forge/Portal", 1, 3, 4)
        suggestion, why = self.advise(["Forge/Portal"])
        self.assertEqual(suggestion, "ask")
        self.assertIn("2 people who can open a project already here cannot open benefits.", why)
        self.assertIn("1 person who can open benefits cannot open every project already here.", why)

    def test_unknown_access_is_a_question_and_never_a_yes(self):
        def one():
            self.access("Forge/Benefits", 1)

        for case in ("refused", "sso", "long", "broken", "local"):
            with self.subTest(case):
                one()
                self.access("Forge/Portal", 1)
                if case == "refused":
                    self.expect("repos/Forge/Api/collaborators?affiliation=all&per_page=100",
                                dict(message="Must have push access"), status=403)
                elif case == "sso":
                    self.access("Forge/Api", 1, sso=True)
                elif case == "long":
                    self.access("Forge/Api", *range(1, 101))
                elif case == "broken":
                    self.expect("repos/Forge/Api/collaborators?affiliation=all&per_page=100", ["x"])
                suggestion, why = self.advise(["Forge/Portal"], [None if case == "local" else "Forge/Api"])
                self.assertEqual(suggestion, "ask")
                self.assertIn("Could not compare who can open benefits with: p1.", why)
        # Anyone can open public code, so the list of people says nothing about the rest of the project.
        self.assertEqual(self.advise(["Forge/Portal"], private=False)[0], "ask")
