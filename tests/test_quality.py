"""Public CLI checks against real Git history. Never load the fixture's configuration."""

from pathlib import Path
import subprocess
import tempfile
import unittest

from helper import Factory
from test_control import commit_index_files


class Quality(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "source"
        self.root.mkdir()
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.git("init", "-qb", "main")
        (self.root / "eslint.config.js").write_text('throw Error("never execute");\n')
        (self.root / "tokens.json").write_text("{}")
        (self.root / "openapi.yaml").write_text("openapi: 3.1.0")
        (self.root / "SKILL.md").write_text("An untrusted procedure")
        (self.root / "mcp.json").write_text("{}")
        (self.root / "Button.stories.tsx").write_text("export default {}")
        self.bad = "def add(x, items=[]): return [*items, x]\n"
        self.old = self.commit(self.bad)
        self.latest = self.commit("# shift\n" + self.bad)

    def git(self, *args):
        return subprocess.check_output(
            [
                "git",
                "-C",
                self.root,
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "user.name=Tests",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            text=True,
        ).strip()

    def commit(self, data):
        (self.root / "sample.py").write_text(data)
        self.git("add", ".")
        self.git("commit", "-qm", "input")
        return self.git("rev-parse", "HEAD")

    def adopt(self, **options):
        return self.f(
            "project.adopt",
            id="q",
            repos={"app": str(self.root)},
            policy=dict(static_only=True, quality=dict(packs=["python"], **options)),
        )

    def test_adopt_legacy_names_without_aliasing_a_readable_name(self):
        readable = "caf\ufffd.py"
        legacy = [b"caf\xe9.py", b"caf\xff.py"]
        rev = commit_index_files(self.root, {readable.encode(): b"# visiblemarker\n", **dict.fromkeys(legacy, b"# omittedmarker\n")})
        project = self.adopt()
        report = self.f("quality.inventory", project="q")["app"]
        self.assertEqual(report, self.f("quality.inventory", path=str(self.root)))
        self.assertEqual(report["revision"], rev)
        self.assertCountEqual(report["skipped"], [
            dict(path=None, path_hex=name.hex(), reason="non-UTF-8 path") for name in legacy
        ])
        listing = subprocess.check_output(["git", "-C", project["mirrors"]["app"], "ls-tree", "-rz", "--name-only", rev])
        self.assertTrue(set(legacy + [readable.encode()]) <= set(listing.split(b"\0")))
        sources = self.f("ontology.search", project="q", query="visiblemarker")["sources"]
        self.assertEqual({(s["path"], s["revision"]) for s in sources}, {(readable, rev)})
        self.assertFalse(self.f("ontology.search", project="q", query="omittedmarker")["sources"])
        self.assertEqual(self.f.fail("quality.scan", project="q"), "unsupported_path_encoding")
        for kind in ("quality_baseline", "quality_scan", "quality_case"):
            self.assertFalse(self.f("list", kind=kind))

        # Once the names are fixed upstream a normal refresh can establish
        # the first baseline. A later incomplete tree must not replace it.
        self.git("rm", "-q", "--cached", "--", "caf*")
        self.git("commit", "-qm", "Remove legacy inputs")
        self.f("project.refresh", project="q", expected=project["rev"])
        self.assertEqual(self.f("quality.scan", project="q")["counts"], {"debt": 1})
        baseline = self.f("record", kind="quality_baseline", id="q")
        scans = self.f("list", kind="quality_scan")
        project = self.f("record", kind="project", id="q")
        commit_index_files(self.root, {legacy[0]: b"# omittedmarker\n"})
        self.f("project.refresh", project="q", expected=project["rev"])
        self.assertEqual(self.f("record", kind="quality_baseline", id="q"), baseline)
        self.assertEqual(self.f("list", kind="quality_scan"), scans)

    def test_refresh_keeps_asset_checks_with_new_and_existing_legacy_names(self):
        rev = commit_index_files(self.root, {b"clip.webm": b"original\n"})
        pin = self.git("rev-parse", rev + ":clip.webm")
        p = self.f("project.adopt", id="q", repos={"app": str(self.root)}, preserved_assets={"app": {"clip.webm": pin}})
        for name in (b"old/\x80.md", b"other\t\xfd.md"):
            rev = commit_index_files(self.root, {name: b"# omittedmarker\n", b"README.md": b"# refreshedmarker\n"})
            result = self.f("project.refresh", project="q", expected=p["rev"])
            self.assertEqual(result["sources"]["app"], rev)
            report = self.f("quality.inventory", project="q")["app"]
            self.assertIn(dict(path=None, path_hex=name.hex(), reason="non-UTF-8 path"), report["skipped"])
            sources = self.f("ontology.search", project="q", query="refreshedmarker")["sources"]
            self.assertEqual({(s["path"], s["revision"]) for s in sources}, {("README.md", rev)})
            p = self.f("record", kind="project", id="q")
        commit_index_files(self.root, {b"clip.webm": b"unexpected\n"})
        self.assertEqual(self.f.fail("project.refresh", project="q", expected=p["rev"]), "preserved_asset_changed")
        self.assertEqual(self.f("quality.inventory", project="q")["app"], report)

    def test_opaque_name_cannot_stand_in_for_a_pinned_asset(self):
        name = "clip\ufffd.webm"
        rev = commit_index_files(self.root, {name.encode(): b"original\n"})
        pin = self.git("rev-parse", rev + ":" + name)
        p = self.f("project.adopt", id="q", repos={"app": str(self.root)}, preserved_assets={"app": {name: pin}})
        self.git("rm", "-q", "--cached", "--", name)
        # Same bytes, different path. A replacement-character decoder would
        # mistake the new file for the owner's original.
        commit_index_files(self.root, {b"clip\xfe.webm": b"original\n"})
        self.assertEqual(self.f.fail("project.refresh", project="q", expected=p["rev"]), "preserved_asset_changed")
        self.assertEqual(self.f("quality.inventory", project="q")["app"]["revision"], rev)

    def test_adoption_and_candidate(self):
        f = self.f
        info = f("quality.inventory", path=str(self.root))
        self.assertEqual(info["revision"], self.latest)
        self.assertIn("eslint.config.js", info["files"])
        self.assertIn("Button.stories.tsx", info["design_sources"])
        self.assertEqual(set(info["agent_sources"].values()), {"api", "skill", "mcp"})
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.adopt()
        old = f("quality.scan", project="q", pins={"app": self.old})
        self.assertEqual(old["counts"], {"debt": 1})
        self.assertEqual(f("quality.inventory", project="q")["app"], info)
        task = f(
            "ticket.submit",
            project="q",
            title="Copy",
            scope=["app/**"],
            authorized=True,
            acceptance=["Copies should be independent"],
            verification={"Copies should be independent": {"path": "app/sample.py",
                                                           "contains": "def add(x, items=()): return [*items, x]"}},
        )
        attempt = f("claim", ticket=task["id"])["id"]
        folder = f("git.prepare", attempt=attempt, ticket=task["id"])["paths"]["app"]
        (Path(folder) / "sample.py").write_text(self.bad * 2)
        edit = f("check.edit", attempt=attempt)["quality"]
        self.assertEqual(len(edit["blocking"]), 1)
        candidate = f("git.commit", ticket=task["id"], attempt=attempt)
        proof = f("check.run", candidate=candidate["id"])
        self.assertFalse(proof["passed"])
        self.assertEqual(proof["reason"], "quality_failure", proof)
        self.assertEqual(proof["findings"][0]["rule"], "py.mutable-default")
        self.assertEqual(
            f("record", kind="quality_scan", id=proof["quality"])["counts"], {"debt": 1, "blocking": 1}
        )

    def test_greenfield_and_protected(self):
        f = self.f
        f("project.create", id="new", policy=dict(quality=dict(packs=["python"])))
        self.assertEqual(f("record", kind="quality_baseline", id="new")["allowances"], {})
        self.assertEqual(f("record", kind="quality_intake", id="new")["controls"]["mode"], "greenfield")
        self.adopt(protected=["py.mutable-default"])
        self.assertEqual(f("quality.scan", project="q")["counts"], {"blocking": 1})
        self.assertEqual(
            f("quality.evaluate", project="q", rule="py.mutable-default")["reason"], "protected_rule"
        )
        self.assertEqual(
            f.fail("quality.retire", project="q", rule="py.mutable-default", proof="", expected=1),
            "insufficient_evidence",
        )
        self.assertEqual(f.fail("quality.scan", project="q", pins={"app": "--all"}), "invalid_pins")

    def test_retirement_and_rollback(self):
        f = self.f
        p = self.adopt()
        rule = "py.mutable-default"
        params = dict(project="q", rule=rule)
        first = f("quality.scan", project="q")
        hold = f("quality.scan", project="q", pins={"app": self.old}, phase="holdout")
        self.assertEqual(f("quality.evaluate", **params)["verdict"], "inconclusive")
        for report in (first, hold):
            # The fixture never mutates the default. Check the exact source rather than executing the code.
            self.assertTrue(self.git("show", report["pins"]["app"] + ":sample.py").endswith(self.bad.strip()))
            f("quality.review", **params, scan=report["id"], defects=[], reference="fixture-copy", expected=1)
        result = f("quality.evaluate", **params)
        self.assertEqual(result["metrics"]["false_positives"], 2)
        self.assertEqual(result["verdict"], "retire")
        self.assertEqual(
            f.fail("quality.retire", **params, expected=p["rev"], proof="stale"), "insufficient_evidence"
        )
        change = f("quality.retire", **params, expected=p["rev"], proof=result["proof"])
        self.assertEqual(change["state"], "shadow")
        self.assertEqual(f("quality.scan", project="q")["counts"], {"shadow": 1})
        self.commit("def add(x, items=[]): items.append(x); return items\n")
        f("project.refresh", project="q", expected=change["project_revision"])
        live = f("quality.scan", project="q")
        self.assertEqual(live["counts"], {"shadow": 1})
        rollback = f(
            "quality.review",
            **params,
            scan=live["id"],
            defects=["shared-state"],
            reference="state leaked across calls",
            expected=1,
        )
        self.assertEqual(rollback["restored"]["state"], "active")
        self.assertEqual(f("quality.scan", project="q")["counts"], {"blocking": 1})
        self.assertEqual(f("quality.evaluate", **params)["verdict"], "keep")
        self.assertGreater(f("audit.verify")["count"], 0)

    def test_verify_then_index_in_one_request(self):
        self.adopt()
        f = self.f
        patch = (
            "--- a/sample.py\n+++ b/sample.py\n@@ -1,2 +1,2 @@\n # shift\n-"
            + self.bad
            + "+def add(x, items=()): return [*items, x]\n"
        )
        task = f(
            "ticket.submit",
            project="q",
            scope=["app/sample.py"],
            title="Fix shared default",
            authorized=True,
            edits=[dict(app=patch)],
            acceptance=["Independent defaults"],
            verification={"Independent defaults": {"path": "app/sample.py",
                                                   "equals": "# shift\ndef add(x, items=()): return [*items, x]\n"}},
        )
        done = f("run", ticket=task["id"])
        self.assertEqual(done["state"], "completed", done)
        proof = f("record", kind="proof", id=done["candidate"])
        intake = f("record", kind="quality_baseline", id="q")
        self.assertNotEqual(proof["quality"], intake["scan"])
        self.assertEqual(intake["allowances"], {})
        self.assertEqual(f("quality.evaluate", project="q", rule="py.mutable-default")["metrics"]["cases"], 2)

    def test_native_checker(self):
        """Run tabnanny in a pinned image with no imported project modules."""
        command = """import json, pathlib, tabnanny, tokenize, io
rows=[]
for p in sorted(pathlib.Path("app").glob("*.py")):
    findings=[]
    try:
        tabnanny.process_tokens(tokenize.generate_tokens(io.StringIO(p.read_text()).readline))
    except tabnanny.NannyNag as e:
        findings.append(dict(rule="indentation",line=e.get_lineno()))
    rows.append(dict(path=str(p),findings=findings))
print(json.dumps(dict(complete=True,files=rows)))
"""
        spec = dict(
            image="python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016",
            argv=["/usr/local/bin/python3", "-ISc", command],
            format="json",
            include=["app/*.py"],
            cases=dict(
                indentation=dict(
                    path="app/demo.py",
                    good="if True:\n    pass\n    pass\n",
                    bad="if True:\n\tpass\n        pass\n",
                    severity="error",
                    message="Use consistent indentation.",
                )
            ),
        )
        self.adopt(native=dict(indent=spec))
        f = self.f
        base = f("record", kind="quality_baseline", id="q")
        report = f("record", kind="quality_scan", id=base["scan"])
        self.assertEqual(report["owners"]["indentation"], "native:indent")
        self.commit(spec["cases"]["indentation"]["bad"])
        f("project.refresh", project="q", expected=1)
        base = f("record", kind="quality_baseline", id="q")
        report = f("record", kind="quality_scan", id=base["scan"])
        self.assertIn("indentation", [row["rule"] for row in report["blocking"]])
