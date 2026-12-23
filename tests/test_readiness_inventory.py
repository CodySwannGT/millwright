"""Project-scoped inventory on real local Git mirrors. No access is requested or exercised."""

import hashlib
import json
import sqlite3
from contextlib import closing
import subprocess
import unittest

from helper import BIN, Factory
from test_control import git, repo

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
