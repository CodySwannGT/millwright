"""Advisories have no authority over source or controls."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
try:
    from guidance_patterns import MAX_FILES, MAX_ROWS, scan
finally:
    sys.path.pop(0)


class GuidancePatterns(unittest.TestCase):
    def test_import_graph(self):
        files = {
            "CLAUDE.md": "@./AGENTS.md\n@docs/../AGENTS.md\n@docs/moved.md\n@../escape.md",
            "AGENTS.md": "@docs/entry.md",
            "docs/entry.md": "@../CLAUDE.md",
        }
        result = scan(files)
        self.assertEqual(result, scan(dict(reversed(list(files.items())))))
        self.assertEqual({r["code"] for r in result},
                         {"import.duplicate", "import.missing", "import.outside", "import.cycle"})
        self.assertNotIn("escape.md", str(result))
        self.assertNotIn("moved.md", str(result))
        files["docs/moved.md"] = "A moved document."
        self.assertNotIn("import.missing", {r["code"] for r in scan(files)})

    def test_skills_and_directives(self):
        skill = "---\nname: booking\ndescription: unprinted\n---\nPerform a task."
        files = {"skills/a/SKILL.md":skill, "skills/b/SKILL.md":skill,
                 "skills/c/SKILL.md":skill+" New version.",
                 "AGENTS.md":"Always use unprinted.\nAlways use unprinted.",
                 "CLAUDE.md":"Never use unprinted.",
                 "other/AGENTS.md":"Never use unprinted."}
        result = scan(files)
        self.assertEqual(sorted(r["code"] for r in result),
                         ["instruction.conflict","instruction.duplicate","skill.conflict","skill.duplicate"])
        self.assertTrue(all(r["source"] in files for r in result))
        self.assertNotIn("unprinted", str(result))

    def test_procedure_signals(self):
        files = {
            "AGENTS.md": "Always delegate every task.\nBefore every tool call, run a reviewer.\n"
                         "Limit yourself to 3 tool calls.",
            "harness.py": "FORCE_DELEGATION = True\nfor _ in range(3):\n    spawn_agent()",
            "agent.ts": "reviewEveryToolCall: true,\nrunReviewer();\nrunReviewer();",
            "runner.sh": "export MAX_AGENT_TURNS=3",
        }
        result = scan(files)
        self.assertEqual({r["code"] for r in result}, {
            "ritual.delegation", "ritual.budget", "ritual.reviewer", "harness.delegation",
            "harness.budget", "harness.reviewer"})
        self.assertEqual([r["line"] for r in result if r["path"] == "agent.ts"], [1,3])
        self.assertTrue(all(set(r) == {"code","path","line","detail"} for r in result))

    def test_protected_and_unrelated(self):
        files = {
            "AGENTS.md": """Always use an independent reviewer before every call.
Before every deployment request authorization.
Limit spend to 3 tool calls for billing policy compliance.
Always delegate if useful.
Never delegate without approval.
```md
Always spawn three subagents.
@deleted.md
```
<!--
@missing.md
-->
Read [the docs](missing.md).""",
            "README.md": "Always delegate every task.",
            "app.py": "MAX_TOOL_CALLS = 2",
            "harness.py": "# FORCE_DELEGATION = True\nMAX_TOOL_CALLS = grant.limit\n"
                          "ALWAYS_DELEGATE = False\nprint('MAX_AGENT_TURNS=2')",
            "/external/AGENTS.md": "Always delegate every task.",
            "../AGENTS.md": "@missing.md",
        }
        self.assertEqual(scan(files), [])

    def test_bounded(self):
        result = scan({"AGENTS.md": "@missing.md\n"*10000})
        self.assertEqual(len(result), MAX_ROWS)
        self.assertEqual(result[-1]["code"], "scan.limit")
        self.assertEqual(scan({str(n):"" for n in range(MAX_FILES+1)})[0]["code"], "scan.limit")
        # Traversal must not recurse on a maliciously deep include chain.
        tree = {"AGENTS.md":"@0.md"}
        tree.update({str(i)+".md":"@"+str(i+1)+".md" for i in range(1400)})
        self.assertEqual([r["code"] for r in scan(tree)], ["import.missing"])
