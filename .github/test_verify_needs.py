"""`Build and smoke test`, which main requires, passes only when every job it needs has passed (checks.yml).

The landing stages run only for the Rust engine's branches and the landing pull requests (engine-rs/LANDING.md).
Elsewhere they are skipped, and that skip alone must not fail the check. Nothing else may pass it: a part that
failed, was cancelled or was skipped, or stages that were skipped where they run.
"""
import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest

WORKFLOW = (Path(__file__).resolve().parent / "workflows/checks.yml").read_text()
RULE = re.search(r"""jq -e --arg stages "\$STAGES" '(.*?)' <<<"\$NEEDS\"""", WORKFLOW, re.S).group(1)
JOBS = ["kept", "source", "rust", "stage-list", "stages", "package", "tests"]


def passes(run, **results):
    """Whether the rule passes when stage-list says `run` and each job of `results` ended so, the rest passing."""
    needs = {job: {"result": results.get(job.replace("-", "_"), "success"), "outputs": {}} for job in JOBS}
    done = subprocess.run(["jq", "-e", "--arg", "stages", run, RULE], input=json.dumps(needs), text=True,
                          capture_output=True, timeout=60)
    return done.returncode == 0


class VerifyNeeds(unittest.TestCase):
    def setUp(self):
        if not shutil.which("jq"):
            self.fail("needs jq, which the check itself runs")

    def test_it_needs_every_other_job(self):
        jobs = re.findall(r"^  ([a-z][a-z-]*):$", WORKFLOW.split("\njobs:\n", 1)[1], re.M)
        # The secret check is required apart, under its own name.
        self.assertEqual(sorted(jobs), sorted(JOBS + ["secrets", "verify"]))
        self.assertIn(f"    needs: [{', '.join(JOBS)}]\n    if: ${{{{ always() }}}}\n", WORKFLOW)
        self.assertIn("    if: needs.stage-list.outputs.run == 'true'\n", WORKFLOW)

    def test_another_pull_request(self):
        self.assertTrue(passes("false", stages="skipped"))
        self.assertTrue(passes("false"))
        for job in ("kept", "source", "rust", "stage_list", "package", "tests"):
            for result in ("failure", "cancelled", "skipped"):
                with self.subTest(job=job, result=result):
                    self.assertFalse(passes("false", stages="skipped", **{job: result}))
        for result in ("failure", "cancelled"):
            self.assertFalse(passes("false", stages=result))

    def test_the_rust_branches_and_landing_pull_requests(self):
        self.assertTrue(passes("true"))
        for result in ("failure", "cancelled", "skipped"):
            with self.subTest(result=result):
                self.assertFalse(passes("true", stages=result))
                self.assertFalse(passes("true", tests=result))

    def test_a_list_that_did_not_say(self):
        """stage-list failed or never ran, so nobody knows whether the stages had to run."""
        for run in ("", "maybe"):
            self.assertFalse(passes(run, stages="skipped"))
            self.assertFalse(passes(run, stage_list="failure", stages="skipped"))

    def test_which_branches_run_the_stages(self):
        condition = re.search(r"RUN: >-\n(.*?)\n        run:", WORKFLOW, re.S).group(1)
        self.assertEqual(sorted(re.findall(r"startsWith\(github\.(\w+), '([^']+)'\)", condition)),
                         sorted([("head_ref", "rust/"), ("head_ref", "landing/"), ("ref_name", "rust/"),
                                 ("ref_name", "landing/"), ("ref_name", "all-tests/rust-")]))


if __name__ == "__main__":
    unittest.main()
