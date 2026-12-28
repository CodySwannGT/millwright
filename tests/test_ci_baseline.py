"""GitHub Actions samples. No network, installation or credentials required."""

import json
import subprocess
import sys
import unittest

from helper import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
from ci_baseline import Unavailable, observe, summarize


def job(seconds=10, **patch):
    data = dict(status="completed", conclusion="success", labels=["linux"],
                created_at="2026-01-01T00:00:00Z", started_at=f"2026-01-01T00:00:{seconds:02d}Z",
                completed_at="2026-01-01T00:01:00Z")
    data.update(patch)
    return data


class Baseline(unittest.TestCase):
    def test_nearest_rank_and_overlap(self):
        jobs = [job(n) for n in range(1, 21)]
        jobs[-1].update(labels=["linux", "linux", "self-hosted"], conclusion="failure")
        data = summarize(jobs)
        self.assertEqual(data["queue_seconds"], dict(observed=20, missing=0, p50=10, p95=19))
        self.assertEqual(data["duration_seconds"], dict(observed=20, missing=0, p50=49, p95=58))
        self.assertEqual(data["total_job_minutes"], 16.5)
        whole, subset = data["by_label"]
        self.assertEqual((whole["jobs"], subset["jobs"], data["jobs"]), (20, 1, 20))
        self.assertEqual(subset["duration_seconds"]["p95"], 40)
        self.assertEqual((whole["failures"], subset["failures"], data["failures"]), (1, 1, 1))

    def test_cancelled_without_runner_and_carried_attempt(self):
        empty = job(0, conclusion="cancelled", runner_id=0, runner_group_id=0,
                    runner_name="", runner_group_name="", steps=[])
        active = dict(empty, runner_id=684, runner_name="builder", steps=[{"status": "completed"}])
        copied = job(5, run_attempt=2, created_at="2026-01-01T00:20:00Z")
        result = summarize([empty, active, copied])
        self.assertEqual([result[k] for k in ("jobs", "cancelled", "excluded_from_timing")], [3, 2, 1])
        self.assertEqual(result["duration_seconds"], dict(observed=2, missing=0, p50=0, p95=60))
        self.assertEqual(result["queue_seconds"], dict(observed=2, missing=0, p50=0, p95=60))
        self.assertEqual(result["total_job_minutes"], 1)
        self.assertNotIn("builder", json.dumps(result))

    def test_absent_invalid_skipped_and_zero(self):
        data = summarize([
            job(0, completed_at=None), job(30, created_at=None, labels=[], conclusion="timed_out"),
            job(10, completed_at="2026-01-01T00:00:00Z", created_at="bad", conclusion="cancelled"),
            job(12, conclusion="skipped"), job(5, status="in_progress", conclusion=None),
        ])
        self.assertEqual(data["queue_seconds"], dict(observed=1, missing=2, p50=0, p95=0))
        self.assertEqual(data["duration_seconds"], dict(observed=1, missing=2, p50=30, p95=30))
        self.assertEqual(data["excluded_from_timing"], 2)
        self.assertEqual(data["total_job_minutes"], .5)
        self.assertEqual(data["missing_labels"], 1)
        self.assertIsNone(data["by_label"][0]["label"])
        self.assertEqual([data[k] for k in ("cancelled", "timed_out", "skipped", "missing_conclusions")],
                         [1, 1, 1, 1])
        empty = summarize([])
        self.assertIsNone(empty["total_job_minutes"])
        self.assertIsNone(empty["queue_seconds"]["p50"])

    def test_single_page_attempt_selection_and_redaction(self):
        calls = []
        label = 'runner"\n\x1b[2J'
        runs = [dict(id=n, run_attempt=2, name="PRIVATE", conclusion="success") for n in range(10, 14)]
        runs[-1].update(run_attempt=None, conclusion="failure")

        def fetch(path, kind, bound):
            calls.append((path, kind, bound))
            if kind == "workflow_runs":
                return runs, 501
            if "/10/" in path:
                return [job(labels=[label], id=33, name="PRIVATE", url="PRIVATE")] * 100, 3
            if "/11/" in path:
                raise Unavailable()
            return [], 0

        data = observe("work/build", 4, fetch)
        self.assertEqual(calls[0], ("/repos/work/build/actions/runs?status=completed&exclude_pull_requests=true",
                                   "workflow_runs", 4))
        self.assertEqual(calls[1:], [
            (f"/repos/work/build/actions/runs/{n}/attempts/2/jobs?page=1", "jobs", 100)
            for n in (10, 11, 12)
        ])
        self.assertEqual(data["jobs"], 100)
        self.assertEqual(data["run_failures"], 1)
        self.assertEqual(data["runs_omitted"], 501)
        self.assertEqual(data["runs_unreadable"], 2)
        self.assertEqual(data["runs_without_jobs"], 1)
        self.assertEqual(data["jobs_omitted_on_readable_pages"], 3)
        self.assertNotIn("PRIVATE", json.dumps(data))
        self.assertNotIn("\x1b", json.dumps(data))
        self.assertEqual(data["by_label"][0]["label"], label)

    def test_input_and_transport_fail_closed(self):
        for args in (["work/project", "--limit", "0"], ["work/project", "--limit", "31"],
                     ["work/.."], ["work/repo?PRIVATE"], ["work/repo", "--PRIVATE"], ["work/repo"]):
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, "-IB", ROOT / "scripts/ci_baseline.py", *args],
                                        capture_output=True, timeout=10, env={"PATH": ""})
                self.assertEqual(result.returncode, 2)
                self.assertFalse(result.stderr)
                self.assertNotIn(b"PRIVATE", result.stdout)
                error = json.loads(result.stdout)
                self.assertFalse(error["ok"])
                expected = ("github_actions_unavailable" if args == ["work/repo"]
                            else "expected_owner_repo_and_limit_1_to_30")
                self.assertEqual(error["reason"], expected)
