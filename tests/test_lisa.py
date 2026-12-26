"""Project migration must describe the checkout without installing or importing it."""
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from helper import Factory
from test_ops import hashes

NAME = "@codyswann/lisa"


class Discovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.f = Factory(root / "controller")
        self.repo = root / "source"
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True)
        # The initial commit must not leave a detached maintenance writer in .git.
        subprocess.run(["git", "-C", self.repo, "-c", "maintenance.auto=false", "-c", "gc.auto=0",
                        "-c", "core.hooksPath=/dev/null",
                        "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
                        "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-qm", "Initial"], check=True)
        self.write("package.json", dict(devDependencies={NAME: "^4.2.0"}, scripts={
            "postinstall": "touch SHOULD_NOT_RUN && node node_modules/@codyswann/lisa/apply",
            "lint": "lisa check", "start": "node app.js"}))

    def write(self, name, data):
        path = self.repo / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return path

    def plan(self, **opts):
        before = hashes(self.repo)
        plan, = self.f("project.migrate", **{"from": "lisa"}, paths=[str(self.repo)], **opts)
        self.assertEqual(before, hashes(self.repo))
        self.assertFalse((self.repo / "SHOULD_NOT_RUN").exists())
        return plan

    def test_scoped_bun_and_partial_apply(self):
        self.write("bun.lock", r'''{
          "lockfileVersion": 1, // resolve from packages, never from workspace requests
          "workspaces": {"": {"devDependencies": {"@codyswann/lisa": "^4.2.0"}}},
          "packages": {
            "other/@codyswann/lisa": ["@codyswann/lisa@5.0.0", ""],
            "@codyswann/lisa": ["@codyswann/lisa@4.3.0", "https://private.invalid/a,}", {},],
          },
        }''')
        self.write("node_modules/" + NAME + "/package.json", dict(name=NAME, version="4.2.9"))
        receipt = dict(schema_version=1, lisa_version="4.1.1", applied_at="2026-06-01T00:00:00Z",
                       apply_mode="postinstall-safe", stale_paths=[".husky/pre-push"])
        self.write(".lisa/apply-receipt.json", receipt)
        plan = self.plan()
        self.assertEqual(plan, self.plan())
        obs = plan["observed"]
        self.assertEqual([obs[k] for k in ("declared", "pinned", "installed", "receipt")],
                         ["^4.2.0", "4.3.0", "4.2.9", "4.1.1"])
        self.assertEqual(obs["packages"][NAME]["locks"], {"bun.lock": "4.3.0"})
        self.assertEqual(obs["lisa_scripts"], ["lint", "postinstall"])
        self.assertEqual(obs["apply_receipts"][".lisa/apply-receipt.json"]["mode"], "postinstall-safe")
        self.assertIn("partial apply:.lisa/apply-receipt.json", obs["unknown"])
        self.assertIn("installed differs from lock:" + NAME, obs["version_gaps"])
        self.assertIn("applied differs from installed:" + NAME, obs["version_gaps"])
        self.assertNotIn("private.invalid", json.dumps(plan))
        self.assertEqual(self.f.fail("project.migrate", apply=plan["id"]), "UNRESOLVED_CONTROLS")

    def test_npm_versions_and_ambiguity(self):
        for lock in (dict(packages={"node_modules/" + NAME: dict(version="4.2.1")}),
                     dict(dependencies={NAME: dict(version="4.2.1")})):
            self.write("package-lock.json", lock)
            obs = self.plan()["observed"]
            self.assertEqual(obs["pinned"], "4.2.1")
            self.assertIsNone(obs["installed"])
            self.assertIsNone(obs["receipt"])
        self.write("bun.lock", dict(packages={NAME: [NAME + "@4.2.9"]}))
        obs = self.plan()["observed"]
        self.assertIsNone(obs["pinned"])
        self.assertIn("conflicting locks:" + NAME, obs["unknown"])
        self.write("package.json", dict(dependencies={"lisa": "1.0.0", NAME: "^4.2.0"}))
        obs = self.plan()["observed"]
        self.assertIsNone(obs["declared"])
        self.assertIn("multiple Lisa packages", obs["unknown"])
        self.assertEqual(set(obs["packages"]), {"lisa", NAME})

    def test_streamed_asset_and_referenced_script(self):
        media = self.repo / "video.bin"
        media.write_bytes(b"z" * (1024 * 1024))
        self.write(".husky/pre-push", "sh nested-control\n")
        self.write("nested-control", "node build.js\n")
        self.write("build.js", "console.log('never executed')\n")
        plan = self.plan()
        observed = plan["observed"]
        self.assertEqual(observed["calls"]["nested-control"], ["build.js"])
        self.assertEqual(observed["files"][media.name]["sha256"], hashlib.sha256(media.read_bytes()).hexdigest())
        with media.open("ab") as output:
            output.write(b"!")
        self.assertNotEqual(plan["id"], self.plan()["id"])

    def test_compact_plan(self):
        ref = "example/lisa/.github/workflows/checks.yml@" + "0" * 40
        self.write(".github/workflows/jobs.yml", f"jobs:\n  test:\n    uses: '{ref}' # pinned\n")
        self.write(".github/workflows/deploy.yml", "jobs:\n  report:\n    uses: owner/lisa/jobs.yml@main\n")
        self.write(".github/workflows/report.yml", "steps:\n  - uses: owner/Lisa@main\n")
        self.write(".husky/pre-push", "echo $A\necho $B\n")
        compact = self.plan(summary=True)
        self.assertEqual(compact["lisa_workflows"][".github/workflows/jobs.yml"], [ref])
        self.assertIn("mutable Lisa workflow:.github/workflows/deploy.yml", compact["holds"])
        self.assertIn("mutable Lisa workflow:.github/workflows/report.yml", compact["holds"])
        self.assertEqual(compact["lisa_workflows"][".github/workflows/report.yml"], ["owner/Lisa@main"])
        self.assertIn("caller:.github/workflows/jobs.yml", compact["holds"])
        self.assertNotIn("mutable Lisa workflow:.github/workflows/jobs.yml", compact["holds"])
        self.assertEqual(compact["holds"]["dynamic caller:.husky/pre-push"], 2)
        self.assertEqual(compact, self.f("project.migrate", status=compact["id"], summary=True))
        detailed = self.f("project.migrate", status=compact["id"])
        self.assertEqual(detailed, self.plan())
        self.assertEqual(sum(compact["holds"].values()), len(detailed["observed"]["unknown"]))
        self.assertEqual(self.f.fail("project.migrate", apply=compact["id"], summary=True), "SUMMARY_READ_ONLY")
        self.assertEqual(self.f("project.migrate", status=compact["id"]), detailed)

    def test_original_template_without_supported_replacement(self):
        path = ".husky/pre-push"
        hook = self.write(path, "#!/bin/sh\nnode scripts/other-check.js\n")
        historical = self.repo.parent / "verified"
        historical.write_bytes(hook.read_bytes())
        sources = {str(self.repo): {"templates": {path: str(historical)}}}
        same = self.plan(sources=sources, summary=True)
        self.assertEqual(same["templates"][path], "exact")
        self.assertNotIn(path, same["replacements"])
        self.assertIn("unsupported template:" + path, same["holds"])
        hook.write_bytes(hook.read_bytes() + b" ")
        changed = self.plan(sources=sources, summary=True)
        self.assertNotEqual(same["id"], changed["id"])
        self.assertEqual(changed["templates"][path], "different")
        self.assertIn("template mismatch:" + path, changed["holds"])
        self.assertNotIn(path, changed["replacements"])

    def test_untrusted_inputs(self):
        self.write("package.json", dict(dependencies={NAME: "https://user:private.invalid@host/pkg"}))
        self.write("bun.lock", '{"packages":{"@codyswann/lisa":["@codyswann/lisa@4.2.2"], "x":1,"x":2}}')
        self.write(".lisa/apply-receipt.json", dict(schema_version=2, lisa_version="9.9.9", version="2.0.0"))
        other = self.repo.parent / "outside"
        other.mkdir()
        (other / "package.json").write_text('{"version":"4.0.1"}')
        target = self.repo / "node_modules" / NAME
        target.parent.mkdir(parents=True)
        target.symlink_to(other, target_is_directory=True)
        obs = self.plan()["observed"]
        self.assertTrue(all(obs[k] is None for k in ("declared", "installed", "receipt", "pinned")))
        self.assertIn("linked version source:node_modules/" + NAME + "/package.json", obs["unknown"])
        self.assertIn("unreadable receipt:.lisa/apply-receipt.json", obs["unknown"])
        self.assertIn("unresolved version source:bun.lock", obs["unknown"])
        self.assertNotIn("private.invalid", json.dumps(obs))

    def test_agent_instructions_are_evidence_only_even_in_mixed_files(self):
        files = {
            "AGENTS.md": "# Project rules\nPreserve my wording\n<!-- LISA_HOST_RULES_START -->\n"
                         "Private instruction\n<!-- LISA_HOST_RULES_END -->\n",
            "CLAUDE.md": "@AGENTS.md\n<!-- Lisa: import the canonical rules -->\n",
            "sub/AGENTS.override.md": "<!-- BEGIN lisa-cross-pollinate: rule:PROJECT_RULES -->",
            ".claude/rules/service.md": "Read .lisa/PROJECT_LEARNINGS.md",
            ".agents/skills/lisa-tools/SKILL.md": "Do something",
        }
        for name, content in files.items():
            self.write(name, content)
        self.write("docs/history.md", "Lisa was retired")
        self.write("other/AGENTS.md", "Use the project's own examples.")
        plan = self.plan()
        compact = self.f("project.migrate", status=plan["id"], summary=True)
        self.assertEqual(set(compact["lisa_guidance"]), files.keys())
        self.assertEqual(compact["lisa_guidance"]["AGENTS.md"], dict(count=2, lines=[3, 5]))
        self.assertEqual(compact["lisa_guidance"][".agents/skills/lisa-tools/SKILL.md"], dict(count=0, lines=[]))
        self.assertNotIn("Private instruction", json.dumps(plan))
        for path in files:
            self.assertIn("Lisa guidance:" + path, compact["holds"])
            self.assertNotIn(path, compact["replacements"])
        self.assertEqual(self.f.fail("project.migrate", apply=plan["id"]), "UNRESOLVED_CONTROLS")

    def test_agent_registration_can_reactivate_lisa_without_a_top_level_instruction(self):
        files = {
            ".codex/agents/lisa/builder.toml": 'name = "project"',
            ".opencode/agents/lisa-builder.md": "Project-specific edits",
            ".opencode/lisa-rules/build.md": "Keep the build reversible.",
            ".opencode/.lisa-managed.json": "{}",
            ".codex/config.toml": "# Project settings\n# LISA MANAGED SERVERS",
            "sub/opencode.jsonc": '{"mcp": {"example": {"_lisaManaged": true}}}',
            "opencode.json": '{"instructions": [".lisa/notes.md"]}',
            ".agents/rules/build.md": "Call Lisa at startup",
            ".github/agents/example.agent.md": "Use lisa-wiki",
            ".mcp.json": '{"mcpServers":{"lisa":{}}}',
        }
        for path, text in files.items():
            self.write(path, text)
        self.write(".codex/agents/melisa.toml", 'name = "Melisa"')
        self.write(".opencode/agents/project.md", "Local review")
        self.write("docs/lisa-builder.md", "Historical notes.")
        plan = self.plan()
        compact = self.f("project.migrate", status=plan["id"], summary=True)
        self.assertEqual(set(compact["lisa_guidance"]), set(files))
        self.assertEqual(compact["lisa_guidance"][".codex/config.toml"], dict(count=1, lines=[2]))
        self.assertEqual(compact["lisa_guidance"][".opencode/agents/lisa-builder.md"], dict(count=0, lines=[]))
        self.assertNotIn("Project-specific edits", json.dumps(plan))
        for path in files:
            self.assertIn("Lisa guidance:" + path, compact["holds"])
            self.assertNotIn(path, compact["replacements"])
        self.assertEqual(self.f.fail("project.migrate", apply=plan["id"]), "UNRESOLVED_CONTROLS")

    def test_gate_declarations(self):
        def sha(s):
            return hashlib.sha256(s.encode()).hexdigest()

        report = "Quality / Browser tests"
        command = "echo should-stay-private"
        self.write("package.json", {"scripts": {"run:tests": command}})
        config = {"runner": "npm run", "tests": {
            "push": "required",
            "pull-request": {"level": "optional", "run": "run:tests"},
            "pre-deploy:dev": "off",
        }, "review": {"pull-request": {"level": "required", "await": report, "posted_by": 17}}}
        path = self.write(".lisa.config.json", {"gates": config})
        plan = self.plan()
        gates = plan["observed"]["gates"]
        self.assertEqual(gates["sha256"], sha(path.read_text()))
        self.assertEqual(gates["runner_sha256"], sha("npm run"))
        self.assertFalse(gates["unresolved"])
        rows = {(x["gate"], x["moment"]): x for x in gates["declarations"]}
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows["tests", "push"]["level"], "required")
        self.assertEqual(rows["tests", "pre-deploy:dev"]["level"], "off")
        self.assertEqual(rows["tests", "pull-request"]["level"], "optional")
        self.assertEqual(rows["tests", "pull-request"]["script_sha256"], sha(command))
        self.assertEqual(rows["tests", "pull-request"]["run_sha256"], sha("run:tests"))
        self.assertEqual(rows["review", "pull-request"]["await_sha256"], sha(report))
        self.assertEqual(rows["review", "pull-request"]["posted_by"], 17)
        self.assertNotIn(command, json.dumps(gates))
        self.assertNotIn(report, json.dumps(gates))
        summary = self.f("project.migrate", status=plan["id"], summary=True)
        self.assertEqual(summary["gates"], dict(required=2, optional=1, off=1, registry_defaults=1, unresolved=0))
        self.write("package.json", {"scripts": {"run:tests": "another"}})
        self.assertNotEqual(self.plan()["observed"]["gates"], gates)
        self.assertEqual(self.f("project.migrate", status=plan["id"]), plan)

    def test_unreadable_gates(self):
        for raw in ('{"gates": {}, "gates": {}}', '{"gates": null}', '{"gates": {"run": false}}',
                    '{"gates": {"tests":{"push":"skipped"}}}', '["gates"]',
                    '{"gates":{"tests":{"push":{"level":"required","run":"unmatched"}}}}',
                    '{"gates":{"tests":{"push":{"level":"optional","posted_by":true}}}}',
                    '{"gates":{"tests":{"push":{"level":"required","arbitrary":"sensitive value"}}}}'):
            with self.subTest(raw=raw):
                self.write(".lisa.config.json", raw)
                obs = self.plan()["observed"]
                self.assertIn("unverified Lisa gates", obs["unknown"])
                self.assertGreater(obs["gates"]["unresolved"], 0)
                self.assertNotIn("sensitive value", json.dumps(obs["gates"]))
