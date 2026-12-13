import json
import os
import subprocess
import sys
import unittest

from helper import Factory, ROOT


class QualityTools(unittest.TestCase):
    def test_project_boundary_and_parity(self):
        f = Factory()
        self.addCleanup(f.close)
        f("project.create", id="garden", policy=dict(quality=dict(packs=["python"])))
        before = f("record", kind="project", id="garden")
        expected = f("quality.evaluate", project="garden", rule="py.mutable-default")
        messages = [
            (
                "initialize",
                dict(
                    protocolVersion="2025-11-25", capabilities={}, clientInfo=dict(name="test", version="1")
                ),
            ),
            ("notifications/initialized", {}),
            ("tools/list", {}),
            ("tools/call", dict(name="quality_intake")),
            ("tools/call", dict(name="evaluate_rule", arguments=dict(rule="py.mutable-default"))),
            ("tools/call", dict(name="quality_intake", arguments=dict(project="other"))),
            ("tools/call", dict(name="quality.retire")),
            ("tools/call", dict(name="guidance_audit")),
            ("tools/call", dict(name="guidance_audit", arguments=dict(project="other"))),
        ]
        requests = [
            dict(jsonrpc="2.0", method=m, params=p, **({} if i == 1 else {"id": i}))
            for i, (m, p) in enumerate(messages)
        ]
        run = subprocess.run(
            [sys.executable, "-IB", ROOT / "scripts/millwright_mcp.py", "--project", "garden"],
            env=dict(os.environ, MW_HOME=str(f.home)),
            text=True,
            capture_output=True,
            input="".join(json.dumps(m) + "\n" for m in requests),
            timeout=20,
            check=True,
        )
        replies = {m["id"]: m for m in map(json.loads, run.stdout.splitlines())}
        self.assertEqual(len(replies[2]["result"]["tools"]), 4)
        self.assertEqual(replies[3]["result"]["structuredContent"]["project"], "garden")
        self.assertEqual(replies[4]["result"]["structuredContent"]["metrics"], expected["metrics"])
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertEqual(replies[6]["error"]["code"], -32602)
        self.assertEqual(replies[7]["result"]["structuredContent"], f("guidance.audit", project="garden"))
        self.assertTrue(replies[8]["result"]["isError"])
        self.assertEqual(f("record", kind="project", id="garden"), before)
        self.assertTrue((ROOT / "skills/millwright-quality/SKILL.md").is_file())
