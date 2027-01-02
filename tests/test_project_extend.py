"""A project that is already here takes in another repository. Real tickets run to a release before, across and after it."""
from pathlib import Path
import sys
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from helper import ROOT
from test_control import git, patch, repo

sys.path.insert(0, str(ROOT / "engine"))
from core import Context, Error
import delivery
import delivery_stack
import guardrails
import knowledge
import project_extend
import quality
import quality_git
import readiness_inventory
import work


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.c = c = Context(self.root / "home", "initial", True)
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        repo(self.root / "web", {"page": "one\n", "about": "one\n"})
        repo(self.root / "api", {"list": "one\n", "README.md": "The price list comes from the warehouse.\n"})
        c.call("project.adopt", dict(id="shop", repos={"web": str(self.root / "web")}, policy=dict(static_only=True)))
        self.enterContext(mock.patch("agents.qualified"))
        self.enterContext(mock.patch("metric_events.host_sample", return_value={"host.load": 0}))

    @property
    def p(self):
        return self.c.need("project", "shop")

    def extend(self, **a):
        a = dict(dict(project="shop", expected=self.p["rev"], name="api", path=str(self.root / "api")), **a)
        return self.c.call("project.extend", {k: v for k, v in a.items() if v is not None})

    def join(self, **a):
        return self.extend(approve=self.extend(**a)["approve"], **a)

    def refused(self, code, *about, **a):
        with self.assertRaises(Error) as found:
            self.extend(**a)
        self.assertEqual(found.exception.code, code)
        for word in about:
            self.assertIn(word, str(found.exception))

    def policy(self, **more):
        return self.c.call("project.policy", dict(project="shop", expected=self.p["rev"], policy=dict(self.p["policy"], **more)))

    def ticket(self, id, new="two\n", old="one\n", more=None, **files):
        """The change to each file, by repository."""
        self.c.call("ticket.submit", dict(
            id=id, project="shop", title="Change " + id, authorized=True, scope=[f"{r}/{f}" for r, f in files.items()],
            acceptance=list(files), verification={r: dict(path=f"{r}/{f}", equals=new) for r, f in files.items()},
            edits=[{r: patch(f, old, new) for r, f in files.items()}] * 4, **(more or {})))
        return id

    def run_(self, id, **a):
        self.c.call("run", dict(ticket=id, **a))
        return self.c.need("ticket", id)

    def done(self, id, **files):
        t = self.run_(self.ticket(id, **files))
        self.assertEqual(t["state"], "completed", t.get("cause"))
        return self.c.need("release", t["release"])["manifest"]


class Adding(Case):
    def test_reading_the_source_again_refuses_what_it_does_not_know_and_names_it(self):
        before = self.p
        with self.assertRaises(Error) as found:
            self.c.call("project.refresh", dict(project="shop", expected=before["rev"], repos={"api": "x"}, branch="main"))
        self.assertEqual(found.exception.code, "unexpected_arguments")
        self.assertIn("branch, repos", str(found.exception))
        self.assertIn("project.extend", str(found.exception))
        self.assertEqual(self.p, before)
        self.c.call("project.refresh", dict(project="shop", expected=before["rev"]))

    def test_the_owner_sees_it_first_and_nothing_else_changes(self):
        self.done("T1", web="page")
        self.c.call("ontology.put", dict(project="shop", id="basket", scope="web", aliases=["cart"], meaning="What somebody wants to buy", source="team"))
        kinds = [k for k, in self.c.db.execute("select distinct kind from records")]
        everything = lambda: {k: self.c.all(k) for k in kinds if k not in ("project", "index", "quality_intake")}
        kept, before = everything(), self.p
        shown = self.extend()
        self.assertEqual((shown["applied"], shown["repositories"], shown["head"]), (False, ["web"], git(self.root / "api", "rev-parse", "HEAD")))
        self.assertIn("Nothing is published", shown["effect"])
        self.assertEqual((everything(), self.p, list((self.c.home / "repos/shop").iterdir())), (kept, before, [self.c.home / "repos/shop/web.git"]))
        self.refused("approval_changed", approve="0" * 64)
        given = dict(project="shop", expected=before["rev"], name="api", path=str(self.root / "api"), approve=shown["approve"])
        added = self.c.call("project.extend", given)
        self.assertEqual((added["applied"], added["repositories"], added["revision"]), (True, ["api", "web"], before["rev"] + 1))
        after = self.p
        # The answer was lost, so the same request comes again.
        again = self.c.call("project.extend", given)
        self.assertEqual((again["applied"], again["already"], again["revision"]), (True, True, after["rev"]))
        self.assertEqual((everything(), self.p), (kept, after))
        changed = ("repos", "mirrors", "inventory", "gaps", "rev", "updated")
        self.assertEqual({k: after[k] for k in before if k not in changed},
                         {k: before[k] for k in before if k not in changed})
        self.assertEqual((after["repos"]["web"], after["mirrors"]["web"], after["inventory"]["web"]),
                         (before["repos"]["web"], before["mirrors"]["web"], before["inventory"]["web"]))
        found = self.c.call("ontology.search", dict(project="shop", query="warehouse"))
        self.assertIn("api", str(found))
        self.assertIn("basket", str(self.c.call("ontology.search", dict(project="shop", query="cart"))))
        self.assertTrue(self.c.call("audit.verify", {})["count"])
        page = self.c.home / "intelligence/shop/project/shop.md"
        self.assertEqual(page.read_text(), knowledge.page_text("project", after))

    def test_the_preview_says_what_new_tickets_may_do(self):
        self.assertIn("New tickets can change this repository too", self.extend()["effect"])
        then = dict(self.p["policy"], allowed_scope=["web/**", "api/**"])
        self.policy(allowed_scope=["web/**"])
        limited, both = self.extend(), self.extend(policy=then)
        self.assertEqual((limited["open"], both["open"]), (False, True))
        self.assertIn("they cannot change this repository yet", limited["effect"])
        self.assertIn("New tickets can change this repository too", both["effect"])

    def test_an_open_question_looks_into_the_new_repository(self):
        fields = dict(days=dict(type="integer", label="How many days?", sources=[dict(repo="api", path="days.json", pointer="/days")]))
        self.policy(intent=dict(hold=dict(scope="Holds", audience=["owner"], fields=fields)))
        self.ticket("T1", web="page", more=dict(rules=["hold"]))
        seen = lambda: [[row.get("value") for row in q["evidence"]] for q in self.c.all("question") if q["state"] == "pending"]
        self.assertEqual(seen(), [[None]])
        (self.root / "api/days.json").write_text('{"days":7}')
        git(self.root / "api", "add", ".")
        git(self.root / "api", "commit", "-qm", "days")
        self.join()
        self.assertEqual(seen(), [[7]])

    def test_an_older_version_rests_this_project_and_this_one_does_not(self):
        self.join()
        # Every version starts nothing in a project with a gap. This one knows that there is none.
        self.assertEqual((self.p["gaps"], project_extend.unread(self.p)), ({"api": project_extend.NEWER}, {}))
        with mock.patch.object(project_extend, "NEWER", "a word it does not know"):
            self.ticket("T1", web="page")
            self.assertEqual(work.blockers(self.c, self.c.need("ticket", "T1")), ["incomplete_inventory"])
        self.assertEqual(work.blockers(self.c, self.c.need("ticket", "T1")), [])
        self.assertEqual(self.c.need("quality_intake", "shop")["gaps"], {})
        for kind in ("dependencies", "documentation"):
            self.assertEqual(self.c.call("project.inventory", dict(project="shop", repo="api", kind=kind))["gaps"], {})
        self.assertNotIn("source_gap", str(self.c.call("mission.status", dict(project="shop"))))
        self.assertEqual(sorted(self.c.call("lanes.assess", dict(project="shop"))["repositories"]), ["api", "web"])
        found = self.c.call("capability.inventory", dict(project="shop"))["sources"]
        self.assertEqual((found["state"], found["coverage"]["unavailable"]), ("current", 0))
        self.assertEqual(guardrails._scope(self.c, self.p)[0], "current")
        self.assertEqual(self.c.call("guidance.audit", dict(project="shop"))["gaps"], {})
        with mock.patch.object(readiness_inventory, "platform_digest", return_value="f" * 64):
            state, seen = readiness_inventory._current(self.c, self.p, for_guidance=True)
        self.assertEqual((state, seen["rechecked"]), ("current", True))
        self.c.call("project.refresh", dict(project="shop", expected=self.p["rev"]))
        self.assertEqual(self.p["gaps"], {"api": project_extend.NEWER})
        # A repository that really cannot be read still stops the work.
        self.c.put("project", "shop", dict(self.p, gaps=dict(self.p["gaps"], lab="source_unavailable")))
        self.assertEqual(work.blockers(self.c, self.c.need("ticket", "T1")), ["incomplete_inventory"])
        self.refused("source_unavailable", "project.refresh", name="lab")

    def test_only_what_was_seen_is_approved(self):
        seen = self.extend()["approve"]
        (self.root / "api/list").write_text("two\n")
        git(self.root / "api", "commit", "-qam", "later")
        self.refused("approval_changed", approve=seen)
        repo(self.root / "other", {"x": "x\n"})
        self.refused("approval_changed", approve=self.extend()["approve"], path=str(self.root / "other"))
        self.refused("approval_changed", approve=self.extend()["approve"], name="prices")
        self.refused("stale_revision", expected=self.p["rev"] + 1)
        self.refused("unexpected_arguments", "repos", repos={})
        self.refused("source_unavailable", path=str(self.root / "nowhere"))
        self.refused("missing_arguments", "path", approve="0" * 64, path=None)
        # It moved on between the last look and the copy.
        before, asked = knowledge.inspect(str(self.root / "api"), "main"), self.extend()["approve"]
        git(self.root / "api", "commit", "-q", "--allow-empty", "-m", "just now")
        with mock.patch.object(knowledge, "inspect", return_value=before):
            self.refused("approval_changed", approve=asked)
        self.assertEqual([x.name for x in (self.c.home / "repos/shop").iterdir()], ["web.git"])
        self.assertEqual(list(self.p["repos"]), ["web"])

    def test_what_a_project_cannot_take_in(self):
        self.refused("repository_name_taken", name="web")
        self.refused("repository_name_taken", name="Web")
        self.refused("repository_already_here", name="site", path=str(self.root / "web"))
        self.refused("unexpected_source", source=dict(url="https://example.invalid/api.git"))
        enrolled = dict(sources=dict(web=dict(path="/elsewhere/web", commit="0" * 40)))
        for code, field, value, asked in (
                ("lane_project", "delivery_lane", {}, {}), ("lane_project", "lane_review", {}, {}),
                ("example_project", "managed", True, {}), ("source_required", "dependencies", enrolled, {}),
                ("source_changed", "dependencies", enrolled, dict(source=dict(path="/elsewhere/api", commit="1" * 40)))):
            with self.subTest(code, field=field), mock.patch.object(
                    self.c, "need", lambda kind, id, real=self.c.need: dict(real(kind, id), **{field: value})):
                self.refused(code, **asked)
        with mock.patch.object(project_extend, "MOST", 1):
            self.refused("too_many_repositories")
        self.c.role = "worker"
        self.refused("denied")
        self.c.role = "owner"
        self.join()
        repo(self.root / "other", {"x": "x\n"})
        self.refused("repository_name_taken", path=str(self.root / "other"))
        self.assertEqual(sorted(self.p["repos"]), ["api", "web"])

    def other(self, **files):
        path = self.root / "other"
        repo(path, {"x": "x\n"})
        for name, text in files.items():
            (path / name).parent.mkdir(parents=True, exist_ok=True)
            (path / name).write_text(text)
        git(path, "add", "-f", ".")
        git(path, "commit", "-q", "--allow-empty", "-m", "more")
        return dict(name="other", path=str(path))

    def stops(self, asked, *reasons):
        """It says why, there is nothing to approve, and an approval does not help."""
        before = self.p
        shown = self.extend(**asked)
        self.assertEqual(({(row["why"], row["what"]) for row in shown["stops"]}, shown["applied"], "approve" in shown),
                         (set(reasons), False, False))
        self.assertIn("Every ticket of the project works with all its repositories", shown["effect"])
        self.refused("would_stop_every_ticket", reasons[0][1], approve="0" * 64, **asked)
        self.assertEqual((self.p, [x.name for x in (self.c.home / "repos/shop").iterdir()]), (before, ["web.git"]))

    def test_what_would_stop_every_ticket_is_refused_at_once(self):
        asked = self.other()
        (self.root / "other/link").symlink_to("x")
        git(self.root / "other", "add", ".")
        git(self.root / "other", "commit", "-qm", "link")
        self.stops(asked, ("unsupported_file", "other/link"))
        big = self.root / "big"
        repo(big, {f"f{n}": "x" * (1 << 20) for n in range(2)})
        self.policy(source_mib=1)
        shown = self.extend(name="big", path=str(big))
        self.assertEqual([row["why"] for row in shown["stops"]], ["source_budget"])
        self.assertIn("approve", self.extend())
        git(self.root / "api", "branch", "-m", "trunk")
        self.refused("git_failed", "branch main")

    def test_a_finding_in_its_files_stops_every_ticket_too(self):
        lock = '{"packages": {"node_modules/a": {"version": "1"}}}'
        self.policy(advisories=["a@1"], max_file_bytes=99)
        self.stops(self.other(**{".env": "MODE=test\n", "package-lock.json": lock, "big": "x" * 100, "requirements.txt": "a==\n"}),
                   ("credentials", "other/.env:1 private material"), ("size", "other/big:1 100"), ("dependency", "other/package-lock.json:1 a@1"),
                   ("manifest", "other/requirements.txt:1 invalid dependency metadata"))
        with mock.patch.object(project_extend, "SHOWN", 2):
            shown = self.extend(name="other", path=str(self.root / "other"))
        self.assertEqual((len(shown["stops"]), shown["count"]), (2, 4))

    def test_old_mistakes_come_along_and_stop_nobody(self):
        asked = self.other(**{"a/app.js": "let a = 1; \nlet b = 2;\n", "b.py": "def b(:\n"})
        self.extend(approve=self.extend(**asked)["approve"], **asked)
        self.done("T1", web="page")
        t = self.c.need("ticket", "T1")
        self.assertEqual([(f["path"], f["rule"]) for f in self.c.need("proof", t["candidate"])["inherited"]],
                         [("other/a/app.js", "format"), ("other/b.py", "syntax")])

    def test_a_check_it_needs_can_come_with_it(self):
        self.policy(strict_controls=True)
        asked = self.other(**{"app/index.html": "<p>hi</p>\n", ".husky/pre-commit": "x\n"})
        hook = self.root / "other/.git/hooks/pre-push"
        hook.write_text("#!/bin/sh\n")
        hook.chmod(0o755)
        self.stops(asked, ("control_conflict", "unregistered source hook pre-push"), ("control_conflict", "unregistered control .husky/pre-commit"),
                   ("control_conflict", "missing rendered version/history verifier for other"))
        then = dict(self.p["policy"], known_hooks=["pre-push"], known_controls=[".husky/pre-commit"])
        self.assertEqual([row["what"] for row in self.extend(policy=then, **asked)["stops"]],
                         ["missing rendered version/history verifier for other"])
        tree = git(self.root / "other", "rev-parse", "HEAD:app")
        then["non_client_entries"] = {"other/app/index.html": dict(tree=tree, reason="It feeds a test, nobody opens it")}
        approve = self.extend(policy=then, **asked)["approve"]
        # The policy is part of what is approved.
        self.refused("approval_changed", approve=approve, policy=dict(then, source_mib=8), **asked)
        self.refused("invalid_quality_policy", policy=dict(then, quality=dict(packs="all")), **asked)
        before = self.p
        self.assertTrue(self.extend(approve=approve, policy=then, **asked)["applied"])
        self.assertEqual((self.p["policy"], self.p["quality_revision"]), (then, before.get("quality_revision", 1) + 1))
        self.assertEqual(self.p["rev"], before["rev"] + 1)
        self.done("T1", web="page")

    def test_a_conflict_that_is_here_already_is_not_its_fault(self):
        (self.root / "web/.husky").mkdir()
        (self.root / "web/.husky/pre-commit").write_text("x\n")
        git(self.root / "web", "add", ".")
        git(self.root / "web", "commit", "-qm", "hook")
        self.c.call("project.refresh", dict(project="shop", expected=self.p["rev"]))
        self.policy(strict_controls=True)
        self.assertIn("approve", self.extend())

    def test_a_rule_that_is_protected_stops_it(self):
        self.policy(quality=dict(packs=["python"], protected=["py.mutable-default"]))
        shown = self.extend(**self.other(**{"old.py": "def f(x=[]):\n    return x\n"}))
        self.assertEqual([(row["why"], row["what"].partition(" ")[0]) for row in shown["stops"]],
                         [("py.mutable-default", "other/old.py:1")])

    def test_what_is_taken_in_does_not_stop_another_ticket(self):
        self.policy(quality=dict(packs=["python"]))
        self.done("T1", web="page")
        allowed = lambda: sum(self.c.need("quality_baseline", "shop")["allowances"].values())
        self.assertEqual(allowed(), 0)
        asked = self.other(**{"old.py": "def f(x=[]):\n    return x\n"})
        self.extend(approve=self.extend(**asked)["approve"], **asked)
        # What is there already stays allowed, as it does in a project that had this repository from the start.
        self.assertEqual(allowed(), 1)
        self.done("T2", web="about")
        self.done("T3", new="three\n", old="two\n", web="about")
        self.assertEqual(allowed(), 1)
        self.policy(source_mib=8)
        self.assertEqual(allowed(), 1)

    def test_a_repository_that_is_here_gets_no_new_allowance(self):
        (self.root / "web/new.py").write_text("def f(x=[]):\n    return x\n")
        self.policy(quality=dict(packs=["python"]))
        git(self.root / "web", "add", ".")
        git(self.root / "web", "commit", "-qm", "debt from elsewhere")
        self.c.call("project.refresh", dict(project="shop", expected=self.p["rev"]))
        allowed = lambda: self.c.need("quality_baseline", "shop")["allowances"]
        self.assertEqual(allowed(), {})
        asked = self.other(**{"old.py": "def g(x=[]):\n    return x\n"})
        self.extend(approve=self.extend(**asked)["approve"], **asked)
        self.assertEqual(sum(allowed().values()), 1)

    def test_a_file_name_that_is_no_text_stops_it_wherever_it_is(self):
        def add(name):  # As bytes, because not every computer can write such a file.
            folder = self.root / name
            entry = b"100644 " + git(folder, "rev-parse", "HEAD:" + ("list" if name == "api" else "page")).encode() + b"\tbad\xff\0"
            subprocess.run(["git", "-C", folder, "update-index", "-z", "--index-info"], input=entry, check=True)
            git(folder, "commit", "-qm", "odd name")
        whole = dict(name="whole", path=str(self.root / "whole"))
        repo(self.root / "whole", {"page": "one\n"})
        self.assertIn("approve", self.extend(**whole))
        add("api")
        self.assertEqual([row["why"] for row in self.extend()["stops"]], ["unsupported_path_encoding"])
        add("web")
        self.c.call("project.refresh", dict(project="shop", expected=self.p["rev"]))
        self.assertEqual([row["why"] for row in self.extend(**whole)["stops"]], ["unsupported_path_encoding"])

    def test_it_only_brings_what_it_had_when_it_joined(self):
        self.policy(quality=dict(packs=["python"]))
        allowed = lambda: sum(self.c.need("quality_baseline", "shop")["allowances"].values())
        asked = self.other(**{"old.py": "def f(x=[]):\n    return x\n", "older.py": "def f(x=[]):\n    return x\n"})
        real = quality_git.inspect_snapshot

        def partial(*args):  # A file name that is no text. Nothing is allowed then until the whole source can be read.
            return (lambda r: dict(r, skipped=[*r["skipped"], dict(path=None, reason="non-UTF-8 path")]))(real(*args))
        with mock.patch("quality_git.inspect_snapshot", partial):
            self.extend(approve=self.extend(**asked)["approve"], **asked)
        self.assertEqual(allowed(), 0)
        for name, text in {"later.py": "def g(x=[]):\n    return x\n", "older.py": "def f(x):\n    return x\n"}.items():
            (self.root / "other" / name).write_text(text)
        git(self.root / "other", "add", ".")
        git(self.root / "other", "commit", "-qm", "one corrected and one new, after it joined")
        self.c.call("project.refresh", dict(project="shop", expected=self.p["rev"]))
        self.assertEqual(allowed(), 1)
        self.assertEqual(self.c.need("quality_scan", self.c.need("quality_baseline", "shop")["scan"])["pins"]["other"],
                         git(self.root / "other", "rev-parse", "HEAD"))
        # From then on one look is enough again.
        self.c.request = "the next day"
        with mock.patch("quality.scan", wraps=quality.scan) as looks:
            self.c.call("project.refresh", dict(project="shop", expected=self.p["rev"]))
        self.assertEqual((looks.call_count, allowed()), (1, 1))

    def test_one_that_could_not_be_read_at_first_did_not_join_later(self):
        """It was part of the project from the start, so there is no commit that it joined with."""
        late = self.root / "late"
        self.c.call("project.adopt", dict(id="two", repos={"web": str(self.root / "web"), "late": str(late)},
                                          policy=dict(static_only=True, quality=dict(packs=["python"]))))
        p = lambda: self.c.need("project", "two")
        refresh = lambda: self.c.call("project.refresh", dict(project="two", expected=p()["rev"]))
        self.assertEqual((list(p()["gaps"]), list(p()["mirrors"])), (["late"], ["web"]))
        repo(late, {"page": "one\n", "old.py": "def f(x=[]):\n    return x\n"})
        # Something else fails after it was copied. The next try starts over and is not stopped by that copy.
        self.c.commit()
        with mock.patch("knowledge.index", side_effect=OSError("the disk is full")), self.assertRaises(OSError):
            refresh()
        self.c.db.rollback()
        self.c.lock()
        mirror = self.c.home / "repos/two/late.git"
        self.assertEqual((list(p()["gaps"]), mirror.is_dir()), (["late"], True))
        # A folder of somebody else at that place stays, as it does when a repository joins.
        git(mirror, "config", "remote.origin.url", str(self.root / "web"))
        with self.assertRaises(Error) as found:
            refresh()
        self.assertEqual((found.exception.code, mirror.is_dir()), ("existing_mirror", True))
        git(mirror, "config", "remote.origin.url", str(late.resolve()))
        refresh()
        self.assertEqual((p()["gaps"], "joined" in p(), p()["inventory"]["late"]["head"]), ({}, False, git(late, "rev-parse", "HEAD")))
        self.assertEqual(sum(self.c.need("quality_baseline", "two")["allowances"].values()), 1)
        self.assertEqual([x.name for x in (self.c.home / "repos").glob(".join-*")], [])
        self.c.request = "the next day"
        refresh()

    def test_a_request_that_was_cut_off_can_be_sent_again(self):
        asked = self.extend()["approve"]
        self.c.commit()
        with mock.patch("knowledge.index", side_effect=OSError("the machine went off")), self.assertRaises(OSError):
            self.extend(approve=asked)
        self.c.db.rollback()
        self.c.lock()
        self.assertTrue((self.c.home / "repos/shop/api.git").is_dir())
        self.assertEqual(list(self.p["repos"]), ["web"])
        # A process that was killed while it copied left its folder.
        (self.c.home / "repos/.join-killed/api.git").mkdir(parents=True)
        self.assertTrue(self.extend(approve=asked)["applied"])
        self.assertEqual([x.name for x in (self.c.home / "repos").iterdir()], ["shop"])
        self.done("T1", api="list")

    def test_a_folder_of_somebody_else_stays(self):
        git(self.root, "clone", "-q", "--bare", str(self.root / "web"), str(self.c.home / "repos/shop/api.git"))
        self.refused("existing_mirror", approve=self.extend()["approve"])
        mirror = self.c.home / "repos/shop/api.git"
        self.assertEqual(git(mirror, "show", "main:page"), "one")
        # A mirror of the same source is only replaced when nobody works from it.
        shutil.rmtree(mirror)
        git(self.root, "clone", "-q", "--bare", str(self.root / "api"), str(mirror))
        (mirror / "worktrees").mkdir()
        self.refused("existing_mirror", approve=self.extend()["approve"])
        (mirror / "worktrees").rmdir()
        mirror.rename(self.root / "kept")
        mirror.symlink_to(self.root / "kept")
        self.refused("existing_mirror", approve=self.extend()["approve"])
        self.assertTrue(mirror.is_symlink())


class Delivering(Case):
    def test_one_ticket_changes_both_and_older_releases_stay(self):
        old = self.done("T1", web="page")
        kept = self.c.all("release")
        self.join()
        self.assertEqual(self.c.all("release"), kept)
        both = self.done("T2", web="about", api="list")
        self.assertEqual((set(old["pins"]), set(both["pins"])), ({"web"}, {"web", "api"}))
        self.assertEqual(both["reconciliation"]["first_release"], {"api": self.p["joined"]["api"]["head"]})
        self.assertEqual(both["reconciliation"]["material"], ["api/list", "web/about"])
        self.assertEqual(git(self.p["mirrors"]["api"], "show", "main:list"), "two")
        later = self.done("T3", new="three\n", old="two\n", api="list")
        self.assertNotIn("first_release", later["reconciliation"])
        self.assertEqual(later["reconciliation"]["material"], ["api/list"])

    def test_a_ticket_that_leaves_the_new_one_alone_still_sends_it_out(self):
        self.done("T1", web="page")
        self.join()
        sent = self.done("T2", web="about")
        self.assertEqual(sent["reconciliation"]["first_release"], {"api": self.p["joined"]["api"]["head"]})
        self.assertIn("api", sent["pins"])

    def test_what_came_into_it_from_elsewhere_still_needs_a_look(self):
        self.done("T1", web="page")
        self.join()
        (self.root / "api/list").write_text("from elsewhere\n")
        git(self.root / "api", "commit", "-qam", "elsewhere")
        # Its own source has moved. The other one is where the factory left it.
        git(self.root / "web", "fetch", "-q", self.p["mirrors"]["web"], "main")
        git(self.root / "web", "reset", "-q", "--hard", "FETCH_HEAD")
        self.c.call("project.refresh", dict(project="shop", expected=self.p["rev"]))
        with self.assertRaises(Error) as found:
            self.run_(self.ticket("T2", web="about"))
        self.assertEqual(found.exception.code, "untracked_commit")

    def test_a_release_that_waits_has_to_be_asked_for_again(self):
        self.done("T1", web="page")
        self.c.call("release.request", dict(
            id="SHIP", project="shop", expected=self.p["rev"], pins=delivery.heads(self.p), authorized=True, title="As it is",
            acceptance=["page"], verification=dict(page=dict(path="web/page", equals="two\n"))))
        shown = self.extend()
        self.assertEqual(shown["releases"], ["SHIP"])
        self.assertIn("The release asked for in SHIP has to be asked for again", shown["effect"])
        self.join()
        self.assertEqual(work.blockers(self.c, self.c.need("ticket", "SHIP")), ["stale_policy"])

    def test_it_can_go_out_without_a_change(self):
        self.done("T1", web="page")
        self.join()
        self.c.call("release.request", dict(
            id="SHIP", project="shop", expected=self.p["rev"], pins=delivery.heads(self.p), authorized=True, title="Both together",
            acceptance=["list"], verification=dict(list=dict(path="api/list", equals="one\n"))))
        t = self.run_("SHIP")
        self.assertEqual(t["state"], "completed", t.get("cause"))
        sent = self.c.need("release", t["release"])["manifest"]
        self.assertEqual((set(sent["pins"]), list(sent["reconciliation"]["first_release"])), ({"web", "api"}, ["api"]))

    def test_what_comes_with_it_makes_a_new_version_for_clients(self):
        first = self.done("T1", web="page")
        self.join()
        # Only the service changes, but the other repository has never been out.
        self.enterContext(mock.patch.object(delivery, "changes", lambda t, policy, real=delivery.changes: dict(real(t, policy), surface="service")))
        second = self.done("T2", web="about")
        third = self.done("T3", new="three\n", old="two\n", web="about")
        self.assertEqual(len({m["version"] for m in (first, second, third)}), 3)
        self.assertEqual([m.get("client_version", m["version"]) for m in (second, third)], [second["version"]] * 2)

    def test_before_the_first_release(self):
        self.join()
        self.assertNotIn("first_release", self.done("T1", web="page", api="list")["reconciliation"])

    def test_a_release_on_its_way_comes_first(self):
        self.run_(self.ticket("T1", web="page"), until="commit")
        t = self.c.need("ticket", "T1")
        for state in project_extend.LANDING:
            self.c.put("ticket", "T1", dict(self.c.need("ticket", "T1"), state=state))
            self.refused("landing_in_progress", "T1")
        self.c.put("ticket", "T1", dict(self.c.need("ticket", "T1"), state=t["state"]))
        d = self.c.put("deployment", "shop", dict(sequence=0, pending="r"))
        self.refused("pending_release")
        self.c.put("release", "r", dict(project="shop", restoring=True))
        self.c.put("deployment", "shop", dict(d, pending=None, active="r"))
        self.refused("pending_release")

    def test_checked_work_from_before_does_not_land_as_it_is(self):
        cid = self.run_(self.ticket("T1", web="page"), until="commit")["candidate"]
        x = self.c.need("candidate", cid)
        shown = self.extend()
        self.assertEqual((shown["tickets"], shown["by_hand"]), ([], ["T1"]))
        self.assertIn("Somebody works on T1 by hand", shown["effect"])
        self.assertEqual((shown["elsewhere"], shown["releases"], shown["open"]), ([], [], True))
        attempt = self.c.need("attempt", self.c.need("ticket", "T1")["attempt"])
        with mock.patch.object(self.c, "all", lambda kind, real=self.c.all: [dict(x, worker="far") for x in real(kind)] if kind == "attempt" else real(kind)):
            away = self.extend()
        self.assertEqual((attempt["worker"], away["tickets"], away["by_hand"], away["elsewhere"]), ("local", [], [], ["T1"]))
        self.assertIn("A remote worker has T1. What it did since it last saved is lost", away["effect"])
        self.join()
        for step in (lambda: work.follow(self.c, self.c.need("ticket", "T1")), lambda: work.current(self.c, "T1"),
                     lambda: delivery.land(self.c, dict(candidate=cid))):
            with self.assertRaises(Error) as found:
                step()
            self.assertIn(found.exception.code, ("stale_base", "stale_policy"))
        with mock.patch.object(work, "working", return_value=True):
            self.c.put("ticket", "T1", dict(self.c.need("ticket", "T1"), state="verifying"))
            self.assertFalse(delivery_stack.standing(self.c, cid))
        self.assertEqual(set(x["bases"]), {"web"})
        self.assertEqual(git(self.p["mirrors"]["web"], "show", "main:page"), "one")

    def test_folders_from_before_are_whole_and_can_be_cleaned_up(self):
        """An older version has no backup of the factory with a compacted folder that lacks a repository of its project."""
        for n in range(3):
            self.done(f"T{n}", new=f"{n + 2}\n", old="one\n" if n < 2 else "2\n", **{"web": ("page", "about", "page")[n]})
        gone, small, third = (self.c.need("ticket", f"T{n}")["last_attempt"] for n in range(3))

        def compact(attempt, **a):
            asked = dict(attempt=attempt, mode="compact", **a)
            return self.c.call("workspace.storage", dict(asked, approve=self.c.call("workspace.storage", asked)["plan"]))

        self.assertTrue(self.c.call("git.prune", dict(attempt=gone))["removed"])
        self.assertEqual(compact(small)["state"], "compact")
        folder = Path(self.c.need("workspace", small)["paths"]["web"])
        self.assertFalse((folder / "page").exists())
        shown = self.extend()
        self.assertIn("1 compacted folders of finished work are unpacked first", shown["effect"])
        with mock.patch("shutil.disk_usage", return_value=mock.Mock(free=0)):
            self.refused("storage_pressure", "T1", "cannot be unpacked", approve=shown["approve"])
        self.assertEqual(list(self.p["repos"]), ["web"])
        self.join()
        self.assertEqual((folder / "page").read_text(), "2\n")
        self.assertEqual([w["id"] for w in self.c.all("workspace") if w.get("storage") and not w.get("removed")], [])
        with self.assertRaises(Error) as found:
            compact(third)
        self.assertEqual(found.exception.code, "older_than_project")
        self.assertIn("api joined the project after this folder was made", str(found.exception))
        self.assertTrue(self.c.call("git.prune", dict(attempt=third))["removed"])
        # A folder that has all of them is as before.
        self.done("T3", api="list")
        self.assertEqual(compact(self.c.need("ticket", "T3")["last_attempt"])["state"], "compact")

    def test_a_lost_folder_from_before_can_be_made_again(self):
        self.done("T1", web="page")
        self.join()
        w = self.c.need("workspace", self.c.need("ticket", "T1")["last_attempt"])
        shutil.rmtree(w["paths"]["web"])
        given = dict(attempt=w["id"])
        if kept := [x["id"] for x in self.c.all("checkpoint") if x["attempt"] == w["id"]]:
            given["checkpoint"] = kept[-1]
        plan = self.c.call("workspace.recover", given)
        self.assertEqual(plan["missing"], ["web"])
        self.assertEqual(self.c.call("workspace.recover", dict(given, approve=plan["plan"]))["restored"], ["web"])

    def test_revisions_that_lack_a_repository_without_a_reason_are_refused(self):
        with self.assertRaises(Error) as found:
            delivery.source(self.p, {})
        self.assertEqual(found.exception.code, "missing_revision")
        self.join()
        old = delivery.source(self.p, {"web": git(self.root / "web", "rev-parse", "HEAD")})
        self.assertEqual(sorted(old), ["web/about", "web/page"])
        # A private file that the policy leaves out of the new repository does not exist in these revisions.
        without = dict(self.p, policy=dict(self.p["policy"], omit_private={"api/.env.stage": "0" * 40}))
        self.assertEqual(delivery.source(without, {"web": git(self.root / "web", "rev-parse", "HEAD")}), old)


if __name__ == "__main__":
    unittest.main()
