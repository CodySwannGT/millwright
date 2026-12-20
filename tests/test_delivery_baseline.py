"""Real local verification without a synthetic change or promotion."""
import tempfile
import unittest
from pathlib import Path

from helper import Factory
from test_control import git, repo


class Baseline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.f = Factory(self.root / "authority")
        self.source = self.root / "src"
        repo(self.source, {"text.md": "expected\n", ".env.stage": "local only\n"})
        self.pin = git(self.source, "rev-parse", "HEAD")
        self.oid = git(self.source, "rev-parse", "HEAD:.env.stage")

    def adopt(self, **changes):
        program = ("from pathlib import Path\n"
                   "assert not Path('.env.stage').exists()\n"
                   "assert Path('text.md').read_text() == 'expected\\n'\n"
                   "print('content')\n")
        command = dict(id="content", cwd="src", cases=["content"], argv=["python3", "-Ic", program])
        policy = dict(checks=[command], required=["content"], omit_private={"src/.env.stage": self.oid})
        policy.update(changes)
        return self.f("project.adopt", id="site", repos={"src": str(self.source)}, policy=policy)

    def prepare(self):
        t = self.f("ticket.submit", project="site", title="Revise text", scope=["src/**"],
                   id="EDIT-41", authorized=True, acceptance=["Revised"],
                   verification={"Revised": ["content"]})
        self.args = dict(ticket=t["id"], attempt=self.f("claim", ticket=t["id"])["id"])
        return Path(self.f("git.prepare", **self.args)["paths"]["src"])

    def test_pinned_local_checks_do_not_authorize_delivery(self):
        self.adopt(check_memory_mib=640, check_scratch_mib=240, source_mib=2)
        (self.source / "text.md").write_text("unstaged")
        result = self.f("check.baseline", project="site")
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["pins"], {"src": self.pin})
        self.assertEqual(result["omitted"], ["src/.env.stage"])
        self.assertEqual(result["tests"][0]["passed_cases"], ["content"])
        for kind in ("ticket", "candidate", "proof", "deployment"):
            self.assertEqual(self.f("list", kind=kind), [])
        mission = self.f("mission.status", project="site")
        self.assertIn("delivery_unproven", [x["reason"] for m in mission["missions"] for x in m["checks"]])
        path = self.prepare()
        self.assertFalse((path / ".env.stage").exists())
        self.assertEqual(git(path, "status", "--porcelain"), "")
        self.assertEqual(self.f("check.edit", attempt=self.args["attempt"], stage="staged")["findings"], [])
        (path / "text.md").write_text("regression\n")
        cid = self.f("git.commit", **self.args)["id"]
        run = self.f("check.run", candidate=cid)
        self.assertFalse(run["passed"])
        self.assertEqual(run["tests"][0]["state"], "failed")
        self.assertTrue((self.source / ".env.stage").exists())

    def test_default_scan_does_not_hide_private_files(self):
        self.adopt(omit_private={})
        result = self.f("check.baseline", project="site")
        self.assertFalse(result["passed"])
        self.assertEqual(result["tests"], [])
        self.assertIn("src/.env.stage", [v["path"] for v in result["findings"]])

    def test_private_pins_are_exact_and_cannot_hide_code(self):
        p = self.adopt(omit_private={"src/.env.stage": "0" * 40})
        self.assertEqual(self.f.fail("check.baseline", project="site"), "private_input_changed")
        policy = dict(p["policy"], omit_private={"src/text.md": git(self.source, "rev-parse", "HEAD:text.md")})
        self.f("project.policy", project="site", expected=p["rev"], policy=policy)
        self.assertEqual(self.f.fail("check.baseline", project="site"), "invalid_private_inputs")

    def test_no_credit_for_exit_status_or_missing_executor(self):
        p = self.adopt(checks=[dict(id="content", argv=["true"], cases=["content"])])
        result = self.f("check.baseline", project="site")
        self.assertFalse(result["passed"])
        self.assertEqual(result["tests"][0]["state"], "inconclusive")
        self.f("project.policy", project="site", expected=p["rev"], policy=dict(p["policy"], checks=[]))
        self.assertEqual(self.f.fail("check.baseline", project="site"), "control_conflict")

    def test_resource_limits_are_bounded(self):
        p = self.adopt()
        for change in (dict(source_mib=True), dict(source_mib=513), dict(check_memory_mib=3073),
                       dict(check_scratch_mib=513), dict(check_memory_mib="512m"),
                       dict(check_scratch_exec="false"), dict(check_memory_mib=5, check_scratch_mib=2)):
            policy = dict(p["policy"], **change)
            p = self.f("project.policy", project="site", expected=p["rev"], policy=policy)
            self.assertEqual(self.f.fail("check.baseline", project="site"), "invalid_resource_limit")

    def test_source_budget_with_binary_input(self):
        # One byte over the smaller project limit. Include a NUL and batch delimiter.
        (self.source / "raw.bin").write_bytes(b"\x00\n" * (1 << 19) + b"x")
        git(self.source, "add", "raw.bin")
        git(self.source, "commit", "-m", "Add binary")
        p = self.adopt(source_mib=1, omit_private={})
        self.assertEqual(self.f.fail("check.baseline", project="site"), "source_budget")
        self.f("project.policy", project="site", expected=p["rev"], policy=dict(p["policy"], source_mib=2))
        report = self.f("check.baseline", project="site")
        self.assertEqual(report["bytes"], (1 << 20) + 1 + len(b"expected\nlocal only\n"))
        self.assertEqual(report["files"], 3)
        self.assertEqual(report["tests"], [])
        self.assertEqual(report["findings"][0]["path"], "src/.env.stage")

    def test_executable_scratch_is_opt_in(self):
        script = ("from pathlib import Path\n"
                  "import subprocess\n"
                  "tool = Path('/tmp/test-tool')\n"
                  "tool.write_bytes(Path('/bin/true').read_bytes())\n"
                  "tool.chmod(0o700)\n"
                  "assert subprocess.run([tool]).returncode == 0\n"
                  "print('content')\n")
        p = self.adopt(checks=[dict(id="content", cases=["content"], argv=["python3", "-Ic", script])])
        self.assertFalse(self.f("check.baseline", project="site")["passed"])
        self.f("project.policy", project="site", expected=p["rev"], policy=dict(p["policy"], check_scratch_exec=True))
        self.assertTrue(self.f("check.baseline", project="site")["passed"])
