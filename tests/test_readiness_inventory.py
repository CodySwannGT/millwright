"""Project-scoped inventory on real local Git mirrors. No access is requested or exercised."""

import hashlib
import json
import sqlite3
from contextlib import closing
import subprocess
import sys
import unittest
from unittest import mock

from helper import BIN, ROOT, Factory
from test_control import git, patch, repo

MISSIONS = [dict(id="onboard", title="Onboard agents", needs=[dict(kind="embedded")])]


class Inventory(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.app = self.f.home / "app"

    def sources(self):
        return self.f("capability.inventory", project="factory")["sources"]

    def check(self):
        status = self.f("mission.status", project="factory", id="onboard")
        return status["missions"][0]["checks"][0]

    def embed(self, path):
        def run(*args):
            out = subprocess.check_output([BIN, "embed", *args], cwd=path)
            return json.loads(out)["result"]
        run("apply", "--expected", run("plan")["expected"])
        git(path, "add", "-f", ".")
        git(path, "commit", "-m", "Add native project guidance")

    def test_multirepo_refresh_and_stale_heads(self):
        web = self.f.home / "web"
        repo(web, {"ui.js": "const x = process.env.WEB_CONFIG;"})
        self.embed(web)
        repo(self.app, {"run.py": "x = os.getenv('VAR_ONE', 'raw-example') or os.environ['VAR_TWO']",
                        ".env.local": "VAL=never-copy", "secrets.yml": "x: ${{ secrets.HIDDEN }}",
                        "ci.yml": "env: ${{ secrets.RELEASE_ACCESS }}"})
        p = self.f("project.adopt", id="factory", repos=dict(app=str(self.app), web=str(web)),
                   missions=MISSIONS)
        self.assertEqual(self.check()["state"], "partial")
        initial = self.sources()
        self.assertEqual(initial["state"], "current")
        self.assertTrue(initial["advisory"])
        self.assertEqual(initial["embedded"]["repositories"]["web"]["state"], "current")
        self.assertEqual(initial["references"], [
            dict(repo="app", path="ci.yml", kind="ci_secret", count=1),
            dict(repo="app", path="run.py", kind="environment", count=2),
            dict(repo="web", path="ui.js", kind="environment", count=1)])
        for value in ("VAR_ONE", "VAR_TWO", "raw-example", "WEB_CONFIG", "RELEASE_ACCESS",
                      "HIDDEN", "never-copy", ".env.local", "secrets.yml"):
            self.assertNotIn(value, json.dumps(initial))
        self.assertFalse(self.f("list", kind="capability"))
        self.assertFalse(self.f("list", kind="ticket"))
        self.embed(self.app)
        self.assertEqual(self.sources(), initial)
        self.f("project.refresh", project="factory", expected=p["rev"])
        self.assertEqual(self.check()["state"], "ready")
        self.f("mission.scan", project="factory")
        self.assertFalse(any("embedded" in t["title"] or "capability" in t["title"]
                             for t in self.f("list", kind="ticket")))
        mirror = p["mirrors"]["app"]
        self.assertEqual(self.sources()["pins"]["app"], git(self.app, "rev-parse", "HEAD"))
        git(mirror, "update-ref", "refs/heads/main", initial["pins"]["app"])
        self.assertEqual(self.check()["state"], "unknown")
        stale = self.sources()
        self.assertEqual(stale["state"], "stale")
        self.assertFalse(stale["references"])
        self.f("ontology.index", project="factory")
        self.assertEqual(self.check()["state"], "partial")

    def test_receipted_block_matches_preview_without_local_text(self):
        f = self.f
        repo(self.app, {"AGENTS.md": "# My project\r\n"})
        self.embed(self.app)
        guide = self.app / "AGENTS.md"
        guide.write_bytes(guide.read_bytes() + b"\r\nLocal addition.\r\n")
        git(self.app, "commit", "-am", "Keep instructions outside the managed block")
        f("project.adopt", id="factory", repos=dict(app=str(self.app)), missions=MISSIONS)
        before = f("audit.verify")
        report = f("guidance.audit", project="factory")["repositories"]["app"]
        self.assertTrue(report["matches_current_mandate"])
        self.assertEqual(report["embedded"]["drift"], "current")
        self.assertEqual(report["embedded"]["paths"], [])
        self.assertEqual(f("audit.verify"), before)
        f("tick")
        self.assertFalse(any("embedded" in t["title"] for t in f("list", kind="ticket")))
        self.assertNotIn("ticket", self.check())
        self.assertEqual(git(self.app, "status", "--porcelain"), "")

    def previous_installation(self):
        repo(self.app, {"AGENTS.md": "Leading rules\n"})
        self.embed(self.app)
        guide = self.app / "AGENTS.md"
        receipt = self.app / ".agents/millwright.json"
        current = guide.read_bytes()
        begin, end = b"<!-- millwright:begin -->", b"<!-- millwright:end -->"
        previous = begin + b"\nEarlier mandate\n" + end
        guide.write_bytes(current.partition(begin)[0] + previous + current.partition(end)[2] + b"Trailing rules\n")
        data = json.loads(receipt.read_bytes())
        data["managed"]["AGENTS.md"]["sha256"] = hashlib.sha256(previous).hexdigest()
        receipt.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
        git(self.app, "commit", "-am", "An earlier integration")
        return guide, current

    def refresh_ticket(self):
        f = self.f
        guide, current = self.previous_installation()
        (self.app / "notes.md").write_text("Before\n")
        git(self.app, "add", "notes.md")
        git(self.app, "commit", "-m", "Keep unrelated notes")
        f("project.adopt", id="factory", repos=dict(app=str(self.app)), missions=MISSIONS,
          policy={"static_only": True})
        f("mission.scan", project="factory")
        check = self.check()
        preview = check["evidence"]["proposal"]
        before = {name: (self.app / name).read_text() for name in preview["after"]}
        self.embed(self.app)
        self.assertEqual(guide.read_bytes(), current + b"Trailing rules\n")
        diff = "".join(patch(name, data, (self.app / name).read_text()) for name, data in before.items())
        ticket = check["ticket"]
        f("ticket.revise", ticket=ticket, expected=1,
          changes=dict(scope=["app/" + path for path in before], edits=[diff], authorized=True))
        return ticket

    def test_refresh_can_finish_after_landing_its_reviewed_files(self):
        f = self.f
        ticket = self.refresh_ticket()
        self.assertEqual(f("explain", ticket=ticket)["reasons"], [])
        checked = f("run", ticket=ticket, until="verify")
        self.assertEqual(checked["state"], "integrating", checked.get("cause"))
        attempt = f("record", kind="attempt", id=checked["attempt"])
        done = f("run", ticket=ticket, **{"continue": attempt["fence"]})
        self.assertEqual((done["state"], done.get("cause")), ("completed", "release active"))
        proof, = f("check.show", candidate=done["candidate"])
        self.assertTrue(proof["passed"])
        self.assertEqual([r["matched"] for r in proof["review"]["criteria"]], [True, True])
        self.assertEqual(self.check()["state"], "ready")

    def test_lost_install_reply_recovers_by_readback_after_monitoring_ends(self):
        self.enterContext(mock.patch.object(sys, "path", [str(ROOT / "engine"), *sys.path]))
        import core
        import delivery

        f = self.f
        ticket = self.refresh_ticket()
        landed = f("run", ticket=ticket, until="land")
        attempt = f("record", kind="attempt", id=landed["attempt"])
        original = delivery.production
        writes, reads = [], []

        def lose_reply(c, release, install=False):
            receipt = original(c, release, install)
            if install:
                writes.append((release["id"], receipt))
                raise core.Error("deployment_uncertain")
            return receipt

        with closing(core.Context(f.home, core.uid())) as c, mock.patch.object(delivery, "production", lose_reply):
            with self.assertRaises(core.Error) as error:
                c.call("run", {"ticket": ticket, "continue": attempt["fence"]})
            self.assertEqual(error.exception.code, "deployment_uncertain")
        (rid, expected), = writes
        stopped = f("record", kind="ticket", id=ticket)
        self.assertEqual((stopped["state"], stopped["cause"]), ("suspended", "deployment_uncertain"))
        self.assertEqual(f("record", kind="release", id=rid)["state"], "installing")
        f("mission.retire", project="factory", id="onboard", expected=1)
        held = f("ticket.hold", ticket=ticket, expected=stopped["rev"], hold=True)
        self.assertEqual(f.fail("release.reconcile", release=rid), "stale_candidate")
        f("ticket.hold", ticket=ticket, expected=held["rev"], hold=False)

        def observe(c, release, install=False):
            self.assertFalse(install)
            reads.append(release["id"])
            return original(c, release)

        with closing(core.Context(f.home, core.uid())) as c, mock.patch.object(delivery, "production", observe):
            active = c.call("release.reconcile", {"release": rid})
            c.commit()
        self.assertEqual(reads, [rid])
        self.assertEqual((active["state"], active["receipt"]), ("active", expected))
        self.assertEqual(f("status", ticket=ticket)["state"], "completed")
        self.assertEqual(len(f("list", kind="attempt")), 1)
        self.assertEqual(len(f("list", kind="release")), 1)

    def test_retiring_monitoring_blocks_a_verified_but_unlanded_proposal(self):
        f = self.f
        ticket = self.refresh_ticket()
        checked = f("run", ticket=ticket, until="verify")
        mirror = f("record", kind="project", id="factory")["mirrors"]["app"]
        initial = git(mirror, "rev-parse", "refs/heads/main")
        f("mission.retire", project="factory", id="onboard", expected=1)
        self.assertEqual(f.fail("git.land", candidate=checked["candidate"]), "ineligible")
        self.assertEqual(git(mirror, "rev-parse", "refs/heads/main"), initial)
        self.assertFalse(f("list", kind="release"))

    def test_landed_refresh_cannot_follow_an_unreviewed_head(self):
        f = self.f
        ticket = self.refresh_ticket()
        stage = f("run", ticket=ticket, until="land")
        self.assertEqual(stage["state"], "staging")
        self.assertEqual(f("record", kind="pr", id=stage["candidate"])["state"], "landed")
        mirror = f("record", kind="project", id="factory")["mirrors"]["app"]
        other = f.home / "newer"
        git(f.home, "clone", "-q", "--no-local", mirror, "newer")
        (other / "notes.md").write_text("Changed outside the proposal\n")
        git(other, "commit", "-am", "Change the head after landing")
        git(other, "push", "-q", "origin", "main")
        problem, = f("ticket.refine", ticket=ticket)["unresolved"]
        self.assertEqual(problem["reason"], "stale_embedded_preview")
        attempt = f("record", kind="attempt", id=stage["attempt"])
        self.assertEqual(f.fail("run", ticket=ticket, **{"continue": attempt["fence"]}), "ineligible")
        self.assertFalse(f("list", kind="release"))

    def test_deferred_refresh_is_rechecked_with_the_next_delivery(self):
        f = self.f
        ticket = self.refresh_ticket()
        checked = f("run", ticket=ticket, until="verify")
        f("git.land", candidate=checked["candidate"], defer_release=True)
        f("ontology.index", project="factory")
        f("mission.scan", project="factory")
        self.assertEqual(self.check()["state"], "ready")
        text = (self.app / "AGENTS.md").read_text()
        note = patch("notes.md", "Before\n", "After\n")
        another = f("ticket.submit", project="factory", title="Update local notes", authorized=True,
                    scope=["app/notes.md", "app/AGENTS.md"], acceptance=["Updated notes"],
                    verification={"Updated notes": dict(path="app/notes.md", equals="After\n")},
                    edits=[note + patch("AGENTS.md", text, text.replace("Trailing rules\n", "")), note])
        failed = f("run", ticket=another["id"])
        self.assertEqual(failed["cause"], "acceptance_mismatch")
        self.assertFalse(f("list", kind="release"))
        done = f("run", ticket=another["id"])
        self.assertEqual(done["state"], "completed")
        self.assertEqual(f("status", ticket=ticket)["release"], done["release"])
        proof, = f("check.show", candidate=done["candidate"])
        preserved = proof["review"]["companions"][ticket]
        self.assertEqual([r["matched"] for r in preserved], [True, True])

    def test_retiring_monitoring_preserves_landed_checks_and_ticket_holds(self):
        f = self.f
        ticket = self.refresh_ticket()
        checked = f("run", ticket=ticket, until="verify")
        f("git.land", candidate=checked["candidate"], defer_release=True)
        f("mission.retire", project="factory", id="onboard", expected=1)
        landed = f("record", kind="ticket", id=ticket)
        self.assertEqual(landed["state"], "integrated")
        held = f("ticket.hold", ticket=ticket, expected=landed["rev"], hold=True)
        note = patch("notes.md", "Before\n", "After\n")
        another = f("ticket.submit", project="factory", title="Update notes", authorized=True,
                    scope=["app/notes.md"], acceptance=["Updated notes"],
                    verification={"Updated notes": dict(path="app/notes.md", equals="After\n")},
                    edits=[note, note])
        self.assertEqual(f.fail("run", ticket=another["id"]), "stale_companion")
        self.assertFalse(f("list", kind="release"))
        f("ticket.hold", ticket=ticket, expected=held["rev"], hold=False)
        stopped = f("record", kind="ticket", id=another["id"])
        self.assertEqual(stopped["state"], "suspended")
        f("ticket.revise", ticket=another["id"], expected=stopped["rev"], changes=dict(authorized=True))
        done = f("run", ticket=another["id"])
        self.assertEqual(done["state"], "completed")
        self.assertEqual(f("status", ticket=ticket)["release"], done["release"])
        proof, = f("check.show", candidate=done["candidate"])
        checks = proof["review"]["companions"][ticket]
        self.assertEqual([r["matched"] for r in checks], [True, True])

    def test_new_local_rules_invalidate_a_reviewed_refresh(self):
        f = self.f
        self.previous_installation()
        p = f("project.adopt", id="factory", repos=dict(app=str(self.app)), missions=MISSIONS)
        f("mission.scan", project="factory")
        initial = self.check()
        ticket = initial["ticket"]
        review = initial["evidence"]["review"]
        scope = sorted(v["path"] for v in review["verification"].values())

        def problems(**changes):
            result = f("ticket.refine", ticket=ticket, changes=changes)
            self.assertFalse(result["grants_execution"])
            return {r["reason"] for r in result["unresolved"]}

        # Ticket edits cannot broaden a refresh or waive its output checks.
        self.assertEqual(problems(scope=scope), set())
        self.assertIn("embedded_scope_changed", problems(scope=scope + ["app/local"]))
        self.assertIn("embedded_verification_changed", problems(scope=scope, verification={}))
        current = f("ticket.revise", ticket=ticket, expected=1, changes=dict(scope=scope, authorized=True))
        self.assertTrue(current["authorized"])
        guide = self.app / "AGENTS.md"
        guide.write_bytes(guide.read_bytes() + b"New project rule\n")
        git(self.app, "commit", "-am", "Keep the new project rule")
        f("project.refresh", project="factory", expected=p["rev"])
        check = self.check()
        self.assertEqual(check["ticket"], ticket)
        self.assertEqual(problems(), {"stale_embedded_preview"})
        self.assertIn("unverified_acceptance", f("explain", ticket=ticket)["reasons"])
        self.assertEqual(f.fail("claim", ticket=ticket), "ineligible")
        refreshed = check["evidence"]["review"]
        self.assertNotEqual(review["embedded_refresh"], refreshed["embedded_refresh"])
        self.assertNotEqual(review["verification"], refreshed["verification"])
        self.assertIn("embedded_verification_changed", problems(embedded_refresh=refreshed["embedded_refresh"]))
        self.assertEqual(problems(**refreshed), set())
        self.assertEqual(f.fail("ticket.revise", ticket=ticket, expected=current["rev"],
                                changes=dict(refreshed, authorized=True)), "review_required")
        updated = f("ticket.revise", ticket=ticket, expected=current["rev"], changes=refreshed)
        self.assertFalse(updated["authorized"])
        self.assertEqual(problems(), set())
        self.assertEqual(f.fail("ticket.refine", ticket=ticket, changes=dict(embedded_refresh=None)),
                         "invalid_embedded_refresh")
        wrong = dict(updated["embedded_refresh"], repository="other")
        self.assertEqual(f.fail("ticket.refine", ticket=ticket, changes=dict(embedded_refresh=wrong)),
                         "invalid_embedded_refresh")
        f("mission.retire", project="factory", id="onboard", expected=1)
        self.assertIn("embedded_mission_inactive", problems())
        self.assertIn(b"New project rule", guide.read_bytes())
        self.assertEqual(f("list", kind="reservation"), [])

    def test_renewed_mission_does_not_reactivate_an_old_authorized_refresh(self):
        f = self.f
        self.previous_installation()
        f("project.adopt", id="factory", repos=dict(app=str(self.app)), missions=MISSIONS)
        f("pause", reason="review")
        f("tick")
        self.assertNotIn("ticket", self.check())
        # As for other needs, the owner can explicitly ask for a private proposal.
        f("mission.scan", project="factory")
        prior = self.check()
        reviewed = prior["ticket"]
        scope = [v["path"] for v in prior["evidence"]["review"]["verification"].values()]
        approved = f("ticket.revise", ticket=reviewed, expected=1, changes=dict(scope=scope, authorized=True))
        self.assertIn("paused", f("explain", ticket=reviewed)["reasons"])
        self.assertEqual(f("ticket.refine", ticket=reviewed)["unresolved"], [])
        f("mission.retire", project="factory", id="onboard", expected=1)
        f("mission.set", project="factory", expected=2, **MISSIONS[0])
        self.assertNotIn("ticket", self.check())

        def blocked():
            issues = f("ticket.refine", ticket=reviewed)["unresolved"]
            self.assertIn("embedded_proposal_closed", [r["reason"] for r in issues])
            self.assertIn("unverified_acceptance", f("explain", ticket=reviewed)["reasons"])

        blocked()
        f("resume")
        f("mission.scan", project="factory")
        fresh = self.check()
        self.assertEqual(fresh["evidence"]["binding"], prior["evidence"]["binding"])
        self.assertNotEqual(fresh["ticket"], reviewed)
        self.assertFalse(f("record", kind="ticket", id=fresh["ticket"])["authorized"])
        self.assertEqual(f("record", kind="ticket", id=reviewed), approved)
        blocked()
        self.assertEqual(f.fail("claim", ticket=reviewed), "ineligible")
        self.assertEqual(f("list", kind="reservation"), [])

    def test_upgrade_uses_pinned_preview_and_proposes_once(self):
        f = self.f
        guide, current = self.previous_installation()
        head = git(self.app, "rev-parse", "HEAD")
        p = f("project.adopt", id="factory", repos=dict(app=str(self.app)), missions=MISSIONS)
        # Simulate the old index before an installation change. A stale
        # verdict on unchanged pins must be recomputed without reindexing.
        with closing(sqlite3.connect(f.home / "state.db")) as db, db:
            idx = json.loads(db.execute("select data from records where kind='index'").fetchone()[0])
            index = json.loads((f.home / "artifacts" / idx["readiness"]).read_bytes())
            index["repositories"]["app"] = dict(state="current", revision=head, paths=[])
            altered = json.dumps(dict(index, platform="0" * 64)).encode()
            idx["readiness"] = hashlib.sha256(altered).hexdigest()
            (f.home / "artifacts" / idx["readiness"]).write_bytes(altered)
            db.execute("update records set data=? where kind='index'", (json.dumps(idx),))
        expected = json.loads(subprocess.check_output([BIN, "embed", "plan"], cwd=self.app))["result"]
        before = f("audit.verify")
        self.assertEqual(self.sources()["state"], "stale")
        check = self.check()
        self.assertEqual(check["reason"], "embedded_behind")
        self.assertEqual(check["evidence"]["source"], "pinned_preview")
        self.assertEqual(check["evidence"]["index"], "stale")
        planned = check["evidence"]["proposal"]
        self.assertEqual(planned["revision"], head)
        self.assertEqual(planned["after"], {e["path"]: e["after"] for e in expected["changes"]})
        self.assertEqual(set(planned["after"]), {"AGENTS.md", ".agents/millwright.json"})
        self.assertEqual(f("audit.verify"), before)
        f("tick")
        first = self.check()["ticket"]
        proposed = f("record", kind="ticket", id=first)
        self.assertIn("embed apply --expected", proposed["instructions"])
        self.assertIn(check["evidence"]["binding"], proposed["instructions"])
        self.assertIn(head, proposed["instructions"])
        bindings = proposed["verification"]
        self.assertEqual(set(bindings), set(proposed["acceptance"]))
        self.assertEqual({v["path"]: v["sha256"] for v in bindings.values()},
                         {"app/" + path: sha for path, sha in planned["after"].items()})
        self.assertTrue(all(v["must_change"] for v in bindings.values()))
        self.assertEqual(proposed["scope"], [])
        self.assertFalse(proposed["authorized"])
        self.assertEqual({r["reason"] for r in f("ticket.refine", ticket=first)["unresolved"]},
                         {"assertion_outside_scope"})
        refinement = f("ticket.refine", ticket=first, changes=dict(scope=[v["path"] for v in bindings.values()]))
        self.assertEqual(refinement["unresolved"], [])
        self.assertFalse(refinement["grants_execution"])
        self.assertEqual(f("mission.scan", project="factory")["agent"][0]["ticket"], first)
        self.assertEqual(self.sources()["state"], "stale")
        self.assertEqual(git(p["mirrors"]["app"], "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.app, "status", "--porcelain"), "")
        # Only a local apply followed by normal source review closes the gap.
        self.embed(self.app)
        self.assertEqual(guide.read_bytes(), current + b"Trailing rules\n")
        self.assertEqual(self.check()["ticket"], first)
        f("project.refresh", project="factory", expected=p["rev"])
        f("mission.scan", project="factory")
        self.assertEqual(self.check()["state"], "ready")
        self.assertEqual(f("record", kind="ticket", id=first)["state"], "cancelled")

    def test_conflicting_and_unmanaged_mirrors_do_not_get_refresh_instructions(self):
        f = self.f
        repo(self.app, {"AGENTS.md": "Rules\n"})
        self.embed(self.app)
        guide = self.app / "AGENTS.md"
        guide.write_bytes(guide.read_bytes().replace(b"millwright:begin -->", b"millwright:begin -->Local edit"))
        git(self.app, "commit", "-am", "Customize inside managed block")
        other = f.home / "other"
        repo(other, {"AGENTS.md": "Unmanaged"})
        f("project.adopt", id="unmonitored", repos=dict(app=str(self.app)))
        f("project.adopt", id="factory", repos=dict(app=str(self.app), other=str(other)), missions=MISSIONS)
        f("pause", reason="review")
        f("tick")
        self.assertFalse(f("list", kind="ticket"))
        f("resume")
        f("tick")
        self.assertEqual({t["project"] for t in f("list", kind="ticket")}, {"factory"})
        checks = f("mission.status", project="factory", id="onboard")["missions"][0]["checks"]
        self.assertEqual([c["reason"] for c in checks], ["embedded_customized", "embedded_unmanaged"])
        self.assertNotEqual(checks[0]["ticket"], checks[1]["ticket"])
        for check in checks:
            t = f("record", kind="ticket", id=check["ticket"])
            self.assertNotIn("embed apply", t["instructions"])
            self.assertNotIn("Local edit", json.dumps(t))
            self.assertFalse(t["authorized"])
        self.assertIn("outside", checks[0]["next"])
        self.assertEqual(checks[0]["evidence"]["proposal"]["path"], "AGENTS.md")
        f("ticket.hold", ticket=checks[0]["ticket"], expected=1, hold=True)
        f("ticket.cancel", ticket=checks[1]["ticket"], expected=1, reason="Not adopted")
        mirror = f("record", kind="project", id="factory")["mirrors"]["app"]
        head = git(mirror, "rev-parse", "HEAD")
        git(mirror, "update-ref", "refs/heads/main", git(mirror, "rev-parse", "HEAD^"))
        self.assertEqual(self.check()["state"], "unknown")
        f("mission.scan", project="factory")
        git(mirror, "update-ref", "refs/heads/main", head)
        f("mission.scan", project="factory")
        actual = {t["id"] for t in f("list", kind="ticket") if "embedded" in t["title"]}
        self.assertEqual(actual, {c["ticket"] for c in checks})
        self.assertTrue(f("record", kind="ticket", id=checks[0]["ticket"])["hold"])
        self.assertIn(b"Local edit", guide.read_bytes())

    def test_ambiguous_ownership_never_proposes_an_automatic_refresh(self):
        f = self.f
        repo(self.app, {"AGENTS.md": "Local rules\n"})
        self.embed(self.app)
        repos = {}
        expected = {
            "ambiguous": "invalid_receipt",
            "broken": "modified_managed_block",
            "extra": "new_integration_path",
            "missing": "missing_managed_path",
            "unreadable": "unreadable_guidance",
        }
        for name in [*expected, "format"]:
            folder = f.home / name
            git(f.home, "clone", "-q", "--no-local", str(self.app), str(folder))
            guide = folder / "AGENTS.md"
            receipt = folder / ".agents/millwright.json"
            if name == "ambiguous":
                receipt.write_text('{"schema": 1,' + receipt.read_text()[1:])
            elif name == "broken":
                guide.write_bytes(guide.read_bytes().replace(b"<!-- millwright:end -->", b""))
            elif name == "extra":
                (folder / "AGENTS.override.md").write_text("Unmanaged override")
            elif name == "missing":
                guide.unlink()
            elif name == "unreadable":
                guide.write_bytes(b"\x00")
            else:
                receipt.write_text(json.dumps(json.loads(receipt.read_bytes())))
                plan = json.loads(subprocess.check_output([BIN, "embed", "plan"], cwd=folder))
                self.assertEqual(plan["result"]["changes"], [])
            git(folder, "add", "-A")
            git(folder, "commit", "-m", "Exercise one boundary")
            repos[name] = str(folder)
        f("project.adopt", id="factory", repos=repos, missions=MISSIONS)
        reports = f("guidance.audit", project="factory")["repositories"]
        for name, reason in expected.items():
            preview = reports[name]["embedded"]
            self.assertEqual((preview["drift"], preview["reason"]), ("unknown", reason))
        self.assertTrue(reports["format"]["matches_current_mandate"])
        f("mission.scan", project="factory")
        checks = f("mission.status", project="factory", id="onboard")["missions"][0]["checks"]
        self.assertEqual({c["evidence"]["proposal"]["repository"] for c in checks}, set(expected))
        self.assertEqual(len({c["ticket"] for c in checks}), len(expected))
        for check in checks:
            t = f("record", kind="ticket", id=check["ticket"])
            self.assertFalse(t["authorized"] or t["scope"] or t.get("verification"))
            self.assertNotIn("embed apply", t["instructions"])

    def test_managed_upgrade(self):
        p = self.f("project.create", id="factory", missions=MISSIONS)
        self.assertEqual(self.check()["state"], "ready")
        # Reproduce a cache from another installed platform and then a pre-inventory index.
        home = self.f.home
        with closing(sqlite3.connect(home / "state.db")) as db, db:
            sql = "update records set data=? where kind='index' and id='factory'"
            idx = json.loads(db.execute("select data from records where kind='index'").fetchone()[0])
            data = json.loads((home / "artifacts" / idx["readiness"]).read_bytes())
            altered = json.dumps(dict(data, platform="prior")).encode()
            idx["readiness"] = hashlib.sha256(altered).hexdigest()
            (home / "artifacts" / idx["readiness"]).write_bytes(altered)
            db.execute(sql, (json.dumps(idx),))
            db.commit()
            self.assertEqual(self.sources()["state"], "stale")
            self.assertEqual(self.check()["state"], "unknown")
            del idx["readiness"]
            db.execute(sql, (json.dumps(idx),))
        self.assertEqual(self.sources()["state"], "unknown")
        self.f("project.refresh", project="factory", expected=p["rev"])
        self.assertEqual(self.check()["state"], "ready")

    def test_bounds_conflict_and_missing_repo(self):
        repo(self.app, {**{f"app{i}.py": "os.environ.get('NOT_ECHOED')" for i in range(67)},
                        "large.js": " " * 262145})
        self.embed(self.app)
        self.f("project.adopt", id="factory", repos=dict(app=str(self.app), missing=str(self.app / "absent")),
               missions=MISSIONS)
        info = self.sources()
        self.assertEqual(info["state"], "partial")
        self.assertEqual(len(info["references"]), 64)
        self.assertEqual(info["coverage"]["omitted_locations"], 3)
        self.assertEqual(info["coverage"]["over_budget"], 1)
        self.assertEqual(info["coverage"]["unavailable"], 1)
        self.assertEqual(self.check()["state"], "unknown")
        (self.app / "AGENTS.override.md").symlink_to("AGENTS.md")
        git(self.app, "add", "AGENTS.override.md")
        git(self.app, "commit", "-m", "Unsafe override")
        self.f("project.adopt", id="other", repos=dict(app=str(self.app)), missions=MISSIONS)
        check = self.f("mission.status", project="other", id="onboard")["missions"][0]["checks"][0]
        self.assertEqual(check["state"], "blocked")
        self.assertEqual(check["evidence"]["repositories"]["app"]["reason"], "unreadable_guidance")
        (self.app / "AGENTS.override.md").unlink()
        (self.app / "AGENTS.override.md").write_bytes((self.app / "AGENTS.md").read_bytes() + b" " * 1048576)
        git(self.app, "add", "AGENTS.override.md")
        git(self.app, "commit", "-m", "Oversized override")
        self.f("project.refresh", project="other", expected=1)
        self.assertEqual(self.f("capability.inventory", project="other")["sources"]["embedded"]["state"],
                         "conflict")
