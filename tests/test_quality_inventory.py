"""Static, offline fixtures. No real project configuration or credentials are required."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helper import ROOT, Factory

sys.path.insert(0, str(ROOT / "engine"))
try:
    import quality_inventory
    from quality_inventory import inventory
finally:
    sys.path.pop(0)


class Inventory(unittest.TestCase):
    def test_streaming_checkout(self):
        class Sparse(dict):
            def __getitem__(self, path):
                if path == "media/large.bin":
                    raise AssertionError("unrelated binary read")
                return super().__getitem__(path)

        controls = {"eslint.config.mjs": b'import c from "./local.js"; export default c;',
                    "local.js": b'export default {rules: {"no-debugger": "error"}}'}
        expected = inventory(controls)
        self.assertIn("local.js", expected["files"])
        self.assertEqual(inventory(Sparse(controls, **{"media/large.bin": None})), expected)

    def test_config_and_provenance(self):
        files = {
            "eslint.config.local.ts": b"""import ui from "eslint-plugin-ui";
import shared from "./defaults";
export default [{ files: ["src/**/*.tsx"], plugins: { ui }, rules: {
  "ui/no-literal": ["error", { max: 8 }], "no-alert": "warn",
  "no-eval": 0, ...shared,
} }];""",
            "defaults.ts": b'export default {"no-debugger": "error"};',
            "eslint.thresholds.json": b'{"cognitiveComplexity": 9, "maxLines": 240}',
            "eslint.exceptions.part2.ts": b'export const table = { "src/demo.tsx": [["rule", "reason", 4]] };',
            "eslint-plugin-ui/rules/no-literal.js": b"module.exports = {create() { throw Error(); }};",
            ".oxlintrc.json": b'{"plugins":["unicorn"],"rules":{"no-unused-vars":"off"}}',
            "app.ts": b"// eslint-disable-next-line no-console, no-debugger -- private reason\n",
            ".env": b"PASSWORD=private-data",
            "package.json": b'{"scripts":{"lint":"eslint --max-warnings 0"},"devDependencies":{"eslint-plugin-ui":"1.1"}}',
            ".github/workflows/style.yml": b"jobs:\n  lint:\n    steps:\n      - run: npx eslint .\n",
        }
        report = inventory(files)
        self.assertEqual(report, inventory(dict(reversed(list(files.items())))))
        self.assertEqual(set(report["files"]), files.keys() - {".env"})
        self.assertNotIn("private", json.dumps(report))
        self.assertTrue(any("spread" in g["reason"] for g in report["gaps"]))
        rows = report["rules"]
        for row in rows:
            self.assertIn(row["path"], files)
            self.assertGreater(row["line"], 0)
            self.assertLessEqual(row["line"], len(files[row["path"]].splitlines()))
            self.assertEqual(len(row["sha256"]), 64)
        self.assertEqual(next(x["line"] for x in rows if x["id"] == "ui/no-literal"), 4)
        self.assertEqual({r["id"] for r in rows if r["path"] == "app.ts"}, {"no-console", "no-debugger"})
        for key in ("no-eval", "no-alert", "ui/no-literal", "no-debugger", "no-literal", "no-unused-vars"):
            self.assertIn(key, {x["id"] for x in rows if x["kind"] == "rule"})
        for key in ("eslint-plugin-ui", "ui", "unicorn"):
            self.assertIn(key, {x["id"] for x in rows if x["kind"] == "plugin"})
        for key, count in (
            ("cognitiveComplexity", 9),
            ("maxLines", 240),
            ("max", 8),
            ("max-warnings", 0),
            ("site-match", 4),
        ):
            self.assertIn((key, count), {(x["id"], x.get("value")) for x in rows})

    def test_ruby_yaml_and_native_inputs(self):
        files = {
            ".rubocop.yml": b"inherit_from: .rubocop.local.yml\nplugins:\n  - rubocop-rspec\n",
            ".rubocop.local.yml": b"""Metrics/MethodLength:
  Max: 13
  Exclude:
    - 'db/migrate/**/*'
Style/Case:
  Enabled: false
""",
            "lib/rubocop/cop/custom/check_alias.rb": b"class CheckAlias; end",
            "example.rb": b"foo # rubocop:disable Metrics/MethodLength",
            "ast-grep/rules/nested.yml": b"id: check-nested\nseverity: error\nrule:\n  pattern: test($A)\n",
            ".husky/pre-push.local": b"npx eslint .\n",
            "pyproject.toml": b'[tool.ruff.lint]\nselect = ["B", "F"]\nignore = ["E501"]\n',
            "architecture.gates.unknown": b"unrecognized format",
            ".semgrepignore": b"tmp/*\n",
            "stylelint.config.js": b"throw new Error('do-not-evaluate')",
        }
        result = inventory(files)
        self.assertEqual(result["files"], {k: hashlib.sha256(v).hexdigest() for k, v in files.items()})
        seen = {(x["kind"], x["id"]) for x in result["rules"]}
        for pair in (
            ("threshold", "Metrics/MethodLength:Max"),
            ("rule", "check-nested"),
            ("plugin", "rubocop-rspec"),
            ("rule", "Custom/CheckAlias"),
            ("exception", "Style/Case"),
            ("exception", "E501"),
            ("rule", "F"),
        ):
            self.assertIn(pair, seen)
        self.assertIn("architecture.gates.unknown", [x["path"] for x in result["gaps"]])
        self.assertNotIn("do-not-evaluate", json.dumps(result))

    def test_a_long_line_is_hashed_once_however_many_rules_it_holds(self):
        names = [f"E{n}" for n in range(3000)]
        for path, text, kind in (
            ("pyproject.toml", "[tool.ruff.lint]\nselect = [" + ", ".join(f'"{x}"' for x in names) + "]\n", "rule"),
            (".rubocop.yml", "plugins: [" + ", ".join(names) + "]\n", "plugin"),
            (".github/workflows/check.yml", "run: " + "ruff check && " * 3000, "script"),
        ):
            with self.subTest(path), patch.object(quality_inventory, "_sha", side_effect=quality_inventory._sha) as read:
                found = [r for r in quality_inventory.inventory({path: text.encode()})["rules"] if r["kind"] == kind]
                line = max(text.splitlines(), key=len)
                self.assertEqual({r["sha256"] for r in found}, {hashlib.sha256(line.encode()).hexdigest()})
                if kind != "script":
                    self.assertEqual({r["id"] for r in found}, set(names))
                self.assertLess(sum(len(c.args[0]) for c in read.call_args_list), 10 * len(text))

    def test_settings_nested_without_end_are_reported_and_not_worked_through(self):
        for levels, reasons in ((150, set()), (3000, {"nested too deeply for static extraction"})):
            text = '{"rules":' * levels + "1" + "}" * levels
            with self.subTest(levels), patch.object(quality_inventory, "_sha", side_effect=quality_inventory._sha) as read:
                found = quality_inventory.inventory({".eslintrc.json": text.encode()})
                self.assertLessEqual(reasons, {g["reason"] for g in found["gaps"]})
                self.assertEqual(bool(found["rules"]), not reasons)
                self.assertLess(sum(len(c.args[0]) for c in read.call_args_list), 400 * len(text))

    def test_preserve_through_lisa_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp).resolve()
            subprocess.run([sys.executable, ROOT / "examples/lisa/generate.py", p], check=True)
            f = Factory(p / "home")
            project = p / "typescript"
            config = project / ".oxlintrc.json"
            original = b'{"rules":{"no-debugger":"error"}}'
            config.write_bytes(original)
            plan = f(
                "project.migrate",
                paths=[str(project)],
                controls={str(project): str(project) + ".controls"},
                **{"from": "lisa"},
            )[0]
            self.assertIn(config.name, plan["observed"]["quality"]["files"])
            f("project.migrate", apply=plan["id"], stop_after_fence=True)
            config.write_bytes(original.replace(b"error", b"off"))
            self.assertEqual(f.fail("project.migrate", resume=plan["id"]), "QUALITY_DRIFT")
            self.assertIn(b"off", config.read_bytes())
            config.write_bytes(original)
            activated = f("project.migrate", resume=plan["id"])
            self.assertEqual(
                activated["quality_preservation"]["retained"][config.name],
                hashlib.sha256(original).hexdigest(),
            )
            ticket = f("status", ticket=activated["ticket"])
            self.assertEqual(ticket["state"], "completed")
            self.assertEqual(len(ticket["evidence"]), 2)
            self.assertEqual(f("ticket.refine", ticket=ticket["id"])["criteria"][0]["instrument"],
                             "migration_readback")
            self.assertEqual(config.read_bytes(), original)
            reverted = f("project.migrate", rollback=plan["id"])
            self.assertEqual(
                reverted["quality_preservation"]["before"], reverted["quality_preservation"]["after"]
            )
            self.assertEqual(config.read_bytes(), original)
