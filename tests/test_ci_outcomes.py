"""Controlled GitHub metadata pages, real private controller and RPC ledger."""
from datetime import datetime, timezone
from io import StringIO
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from helper import BIN, ROOT, Factory
from test_control import repo

sys.path.insert(0, str(ROOT / "scripts"))
import ci_outcomes as ci

SOURCE = "github-actions:sample/garden:checks.yml"


def timestamp(n):
    return datetime.fromtimestamp(n, timezone.utc).isoformat().replace("+00:00", "Z")


def run(rid, **changes):
    return dict(dict(id=rid, run_attempt=1, repo="Sample/Garden", repository_id=33,
                     status="completed", conclusion="success", updated_at="2026-01-01T12:00:00Z",
                     path=".github/workflows/checks.yml"), **changes)


def job(rid, jid, seconds, conclusion="success", *, age=90, **changes):
    end = int(time.time()) - age
    return dict(dict(id=jid, run_id=rid, run_attempt=1, created_at=timestamp(end - seconds - 2),
                     started_at=timestamp(end - seconds),
                     completed_at=timestamp(end), conclusion=conclusion, status="completed",
                     name="PRIVATE", labels=["PRIVATE"]), **changes)


def args(**changes):
    a = dict(repository="Sample/Garden", workflow="checks.yml", project="garden", objective="speed",
             limit=2, lookback=None, allow_gap=False, record=False)
    return SimpleNamespace(**dict(a, **changes))


class Pages:
    def __init__(self):
        self.runs = [run(5, conclusion="failure"), run(4)]
        self.jobs = {5: [job(5, 50, 85, "failure"), job(5, 51, 0, "skipped"), job(5, 52, 0, "cancelled")],
                     4: [job(4, 41, 0), job(4, 42, 45, age=750000)]}
        self.calls = []
        self.omitted = 8
        self.truncated = 0

    def __call__(self, path, kind, limit, *, fields):
        self.calls.append(path)
        if kind == "workflow_runs":
            return self.runs, self.omitted
        return self.jobs[int(path.split("/runs/")[1].split("/")[0])], self.truncated


class Observations(unittest.TestCase):
    def test_reject_empty_partial_or_ambiguous_attempts(self):
        cases = [
            ([job(5, 50, 0, "skipped")], "run_without_timed_jobs"),
            ([job(5, 50, 10)], "missing_failed_job"), ([job(5, 50, -1)], "invalid_job_timing"),
            ([job(5, 50, 10, "timed_out", completed_at=None)], "invalid_github_timestamp"),
            ([job(5, 50, 10, status="in_progress")], "invalid_or_incomplete_job"),
            ([job(5, 50, 10, run_attempt=2)], "invalid_or_incomplete_job"),
            ([job(3, 50, 10)], "invalid_or_incomplete_job"),
            ([job(5, 50, 10, None)], "invalid_or_incomplete_job"),
            ([job(5, 41, 10, "failure")], "duplicate_job"),
        ]
        o = dict(rev=1, standing=dict(seconds=604800), source=SOURCE)
        for rows, reason in cases:
            pages = Pages()
            pages.jobs[5] = rows
            with self.subTest(reason=reason), self.assertRaisesRegex(ci.Invalid, reason):
                ci.sample(args(), o, {}, pages)
        for conclusion in ("success", "timed_out", "neutral"):
            pages = Pages()
            next(r for r in pages.runs if r["id"] == 5).update(conclusion=conclusion)
            pages.jobs[5] = []
            with self.subTest(conclusion), self.assertRaisesRegex(ci.Invalid, "run_without_jobs"):
                ci.sample(args(), o, {}, pages)
        pages = Pages()
        pages.truncated = 1
        with self.assertRaisesRegex(ci.Invalid, "incomplete_job_page"):
            ci.sample(args(), o, {}, pages)
        for extra in (dict(repo="wrong/repo"), dict(path=".github/workflows/other.yml"),
                      dict(status="in_progress"), dict(repository_id=902)):
            pages = Pages()
            pages.runs[1].update(extra)
            with self.assertRaisesRegex(ci.Invalid, "invalid_or_unexpected_run"):
                ci.sample(args(), o, {}, pages)

    def test_a_run_cancelled_before_any_job_counts_as_excluded(self):
        # GitHub cancels a queued run when a newer push supersedes it, before any job exists.
        o = dict(rev=1, standing=dict(seconds=604800), source=SOURCE)
        pages = Pages()
        pages.runs.insert(1, run(6, conclusion="cancelled"))
        pages.jobs[6] = []
        report = ci.sample(args(limit=3), o, {}, pages)[0]
        self.assertEqual(report["excluded"]["cancelled_before_jobs"], 1)
        self.assertEqual(report["jobs"], 5)
        plain = ci.sample(args(), o, {}, Pages())[0]
        self.assertNotIn("cancelled_before_jobs", plain["excluded"])
        self.assertEqual(report["duration_seconds"], plain["duration_seconds"])
        # A jobless attempt is never cached, so the next observation reads it again.
        updated = ci.sample(args(limit=3), o, {}, pages)[2]
        self.assertEqual(len(updated["attempts"]), 2)
        pages = Pages()
        pages.runs.insert(1, run(6, conclusion="cancelled"))
        pages.jobs[6] = []
        ci.sample(args(limit=3), o, updated, pages)
        self.assertEqual(sum("/runs/6/" in path for path in pages.calls), 1)
        # A sample with no timed job at all proves nothing.
        pages = Pages()
        pages.runs = [run(6, conclusion="cancelled")]
        pages.jobs[6] = []
        with self.assertRaisesRegex(ci.Invalid, "no_timed_jobs"):
            ci.sample(args(limit=1), o, {}, pages)
        # A positive total with no rows is a partial page, not a jobless run.
        pages = Pages()
        pages.runs.insert(1, run(6, conclusion="cancelled"))
        pages.jobs[6] = []
        pages.truncated = 1
        with self.assertRaisesRegex(ci.Invalid, "incomplete_job_page"):
            ci.sample(args(limit=3), o, {}, pages)
        # Whatever did run still needs its jobs. A failure without one could not start, which has its own test.
        for conclusion in ("success", "timed_out", "skipped", "neutral"):
            pages = Pages()
            pages.runs.insert(1, run(6, conclusion=conclusion))
            pages.jobs[6] = []
            with self.subTest(conclusion=conclusion), self.assertRaisesRegex(ci.Invalid, "run_without_jobs"):
                ci.sample(args(limit=3), o, {}, pages)

    def test_only_a_native_array_page_is_read_as_rows(self):
        import ci_baseline
        read = ci_baseline.read
        self.assertEqual(read({"total_count": 0, "kind": "array", "rows": []}, 100), ([], 0))
        self.assertEqual(read({"total_count": 2, "kind": "array", "rows": [{"id": 1}]}, 100), ([{"id": 1}], 1))
        # What the projection gives for an object, null, a missing list, a missing or textual count, or a bare list.
        for result in ({"total_count": 0, "kind": "object", "rows": None}, {"total_count": 0, "kind": "object", "rows": []}, {"total_count": 0, "kind": "null", "rows": None},
                       {"total_count": None, "kind": "array", "rows": []}, {"total_count": "0", "kind": "array", "rows": []},
                       {"total_count": 0, "kind": "array", "rows": [1]}, {"total_count": 0, "kind": "array", "rows": [{}]},
                       {"total_count": 3, "kind": "array", "rows": [{}] * 4}, {"total_count": 4, "kind": "array", "rows": [{"id": 1}] * 4},
                       {"total_count": True, "kind": "array", "rows": []}, {"total_count": 1.0, "kind": "array", "rows": []}):
            with self.subTest(result=result), self.assertRaises(ci_baseline.Unavailable):
                read(result, 3 if len(result["rows"] or []) == 4 else 100)
        # The projection keeps the page's own type beside the rows, and only an array yields rows.
        projection = ci_baseline.project("jobs", "id,conclusion")
        self.assertEqual(projection, '{total_count, kind: (.jobs|type), '
                                     'rows: (if (.jobs|type) == "array" then [.jobs[] | {id,conclusion}] else null end)}')
        # page() sends exactly that filter to gh and reads its reply through read(), on every host and without jq.
        calls = []

        def replying(reply):
            def run(argv, **kwargs):
                calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(reply).encode(), stderr=b"")
            return run
        with patch.object(ci_baseline.subprocess, "run", replying({"total_count": 1, "kind": "array", "rows": [{"id": 7, "conclusion": "success"}]})):
            self.assertEqual(ci_baseline.page("repos/o/r/actions/runs/5/jobs?filter=all", "jobs", 100, fields="id,conclusion"),
                             ([{"id": 7, "conclusion": "success"}], 0))
        self.assertEqual(calls[-1], ["gh", "api", "--hostname", "github.com", "--method", "GET",
                                     "repos/o/r/actions/runs/5/jobs?filter=all&per_page=100", "--jq", projection])
        for reply in ({"total_count": 0, "kind": "object", "rows": None}, {"total_count": 0, "kind": "null", "rows": None}):
            with self.subTest(reply=reply), patch.object(ci_baseline.subprocess, "run", replying(reply)), \
                    self.assertRaises(ci_baseline.Unavailable):
                ci_baseline.page("repos/o/r/actions/runs/5/jobs?filter=all", "jobs", 100, fields="id,conclusion")

    def test_retry_ignores_prior_execution_with_new_job_id(self):
        pages = Pages()
        pages.runs = [run(5, run_attempt=2)]
        copied = job(5, 501, 54, age=1000, run_attempt=2, created_at=timestamp(int(time.time()) - 200))
        current = job(5, 502, 8, run_attempt=2)
        pages.jobs[5] = [copied, current]
        o = dict(source="github", rev=1, standing=dict(seconds=86400))
        report, events, cached, _ = ci.sample(args(limit=1), o, {}, pages)
        self.assertEqual(report["excluded"]["carried"], 1)
        self.assertEqual([x["amount"] for x in events], [8])
        again, replayed, _, _ = ci.sample(args(limit=1), o, cached, pages)
        self.assertEqual(again["cached_attempts"], 1)
        self.assertEqual(replayed, events)
        pages.jobs[5] = [copied]
        with self.assertRaisesRegex(ci.Invalid, "run_without_timed_jobs"):
            ci.sample(args(limit=1), o, {}, pages)
        pages.jobs[5] = [dict(current, created_at=None)]
        with self.assertRaisesRegex(ci.Invalid, "invalid_github_timestamp"):
            ci.sample(args(limit=1), o, {}, pages)

    def test_timeout_and_retry_identity(self):
        pages = Pages()
        pages.runs[0] = run(5, run_attempt=2, conclusion="timed_out")
        pages.jobs[5] = [job(5, 501, 240, "timed_out", run_attempt=2)]
        o = dict(rev=1, standing=dict(seconds=604800), source=SOURCE)
        report, events, cached, head = ci.sample(args(), o, {}, pages)
        self.assertEqual([e["kind"] for e in events], ["duration_seconds", "failed", "duration_seconds"])
        a, b = events[:2]
        for k in ("subject", "release", "cohort", "at", "source"):
            self.assertEqual(a[k], b[k])
        self.assertEqual((a["amount"], b["amount"], report["failed"]), (240, 1, 1))
        self.assertEqual(report["prior_attempts_outside_sample"], 1)
        self.assertNotIn("PRIVATE", json.dumps([report, events, cached]))
        self.assertIn("/runs/5/attempts/2/jobs?page=1", pages.calls[1])
        pages.runs[0] = run(5, run_attempt=3)
        pages.jobs[5] = [job(5, 502, 5, run_attempt=3)]
        new, updated, _, _ = ci.sample(args(), o, cached, pages)
        self.assertEqual(new["cached_attempts"], 1)
        self.assertNotEqual(a["id"], updated[0]["id"])
        self.assertNotEqual(a["release"], updated[0]["release"])
        with self.assertRaisesRegex(ci.Invalid, "ci_repository_changed"):
            ci.sample(args(), o, dict(cached, repository_id=100), pages)

    def controller(self):
        f = Factory()
        self.addCleanup(f.close)
        repo(f.home / "seed", {"level": "1\n"})
        f("project.adopt", id="garden", repos={"seed": str(f.home / "seed")}, policy={"static_only": True})
        spec = dict(id="speed", project="garden", metric="duration_seconds", direction="minimize",
                    source=SOURCE, cohort="ci", denominator="jobs", window=0, min_sample=2,
                    baseline=90, target=60, guardrails={"failed": 0}, privacy="scoped", stop="failure",
                    freshness=604800, standing=dict(seconds=604800, statistic="p95"))
        f("objective.set", **spec)
        f.spec = spec
        return f

    def test_private_controller_preview_retry_and_discontinuity(self):
        f = self.controller()
        env = dict(MW_HOME=str(f.home), MW_OPERATOR_HOME=str(f.home / "operator"))
        pages = Pages()
        with patch.dict(os.environ, env):
            for change in (dict(project="elsewhere"), dict(workflow=None), dict(repository="Sample/Other")):
                with self.assertRaisesRegex(ci.Invalid, "ci_objective_mismatch"):
                    ci.observe(args(**change), pages)
            self.assertEqual(pages.calls, [])
            preview = ci.observe(args(), pages)
            self.assertFalse(preview["recorded"])
            self.assertEqual(preview["runs_omitted"], 8)
            self.assertEqual(preview["excluded"], dict(skipped=1, cancelled=1, outside_window=1))
            self.assertEqual(preview["duration_seconds"], dict(observed=2, missing=0, p50=0, p95=85))
            self.assertIn("/actions/workflows/checks.yml/runs?status=completed", pages.calls[0])
            self.assertEqual(len(pages.calls), 3)
            self.assertEqual(f("list", kind="measurement"), [])
            for _ in range(2):
                report = ci.observe(args(record=True), pages)
                self.assertTrue(report["recorded"])
                self.assertEqual(report["cached_attempts"], 2)
                outcome = report["outcome"]
                self.assertEqual((outcome["standing"]["condition"], outcome["estimate"], outcome["guards"]),
                                 ("guardrail", 85, {"failed": 1}))
                self.assertEqual(outcome["population_digest"], f("objective.result", id="speed")["population_digest"])
                self.assertEqual(len(f("list", kind="measurement")), 3)
            self.assertEqual(len(pages.calls), 5)
            pages.runs = [run(7), run(6)]
            pages.jobs = {i: [job(i, i*10, 10)] for i in (6, 7)}
            self.assertTrue(ci.observe(args(), pages)["gap"])
            with self.assertRaisesRegex(ci.Invalid, "ci_gap"):
                ci.observe(args(record=True), pages)
            self.assertEqual(len(f("list", kind="measurement")), 3)
            self.assertTrue(ci.observe(args(record=True, allow_gap=True), pages)["gap"])
            self.assertFalse(ci.observe(args(), pages)["gap"])
            self.assertEqual(len(f("list", kind="measurement")), 5)
            for file in (f.home / "operator/.ci-observe").glob("*.json"):
                self.assertEqual(file.stat().st_mode & 0o077, 0)
                self.assertNotIn("PRIVATE", file.read_text())
            bad = subprocess.run([BIN, "ci", "observe", "Sample/Garden", "--project", "garden",
                                  "--objective", "speed", "--workflow", "different.yml"],
                                 env=dict(env, PATH=os.environ["PATH"], HOME=str(f.home)), capture_output=True)
            self.assertEqual(json.loads(bad.stdout)["reason"], "ci_objective_mismatch")

    def test_recover_a_recorded_head_beyond_thirty_without_waiving_history(self):
        f = self.controller()
        pages = Pages()

        def latest(head, count):
            pages.runs = [run(i, conclusion="failure" if i == 60 else "success")
                          for i in range(head, head-count, -1)]
            pages.jobs = {r["id"]: [job(r["id"], r["id"]*10, 10, r["conclusion"])] for r in pages.runs}

        with patch.dict(os.environ, MW_HOME=str(f.home), MW_OPERATOR_HOME=str(f.home / "operator")):
            for limit in (0, 101):
                with self.assertRaisesRegex(ci.Invalid, "invalid_ci_scope_or_limit"):
                    ci.observe(args(limit=limit), pages)
            self.assertFalse(pages.calls)
            latest(54, 2)
            ci.observe(args(record=True), pages)
            latest(100, 30)
            with self.assertRaisesRegex(ci.Invalid, "ci_gap"):
                ci.observe(args(record=True, limit=30), pages)
            latest(100, 47)
            preview = ci.observe(args(limit=47), pages)
            self.assertFalse(preview["gap"])
            self.assertEqual((preview["runs"], preview["failed"]), (47, 1))
            self.assertEqual(len(f("list", kind="measurement")), 2)
            for _ in range(2):
                result = ci.observe(args(limit=47, record=True), pages)
                self.assertEqual(result["cached_attempts"], 47)
                self.assertEqual(result["outcome"]["guards"], {"failed": 1})
                self.assertEqual(len(f("list", kind="measurement")), 49)
            latest(201, 100)
            with self.assertRaisesRegex(ci.Invalid, "ci_gap"):
                ci.observe(args(limit=100, record=True), pages)
            self.assertEqual(len(f("list", kind="measurement")), 49)

    def test_lookback_stops_at_overlap_and_records_the_intervening_failures_once(self):
        f = self.controller()
        pages = Pages()
        pages.runs = [run(i, conclusion="failure" if i == 101 else "success") for i in range(187, 0, -1)]
        pages.jobs = {r["id"]: [job(r["id"], r["id"] * 10, 50, r["conclusion"])] for r in pages.runs}
        calls = []
        start = 87

        def fetch(path, kind, limit, *, fields):
            if kind == "workflow_runs":
                calls.append(limit)
                return pages.runs[start:start+limit], len(pages.runs) - start - limit
            return pages(path, kind, limit, fields=fields)

        with patch.dict(os.environ, MW_HOME=str(f.home), MW_OPERATOR_HOME=str(f.home / "operator")):
            def observe(**kw):
                return ci.observe(args(limit=30, **kw), fetch)

            first = observe(lookback=100, record=True)
            self.assertIsNone(first["coverage"]["previous_head"])
            self.assertEqual((calls, first["runs"], len(pages.calls)), ([30], 30, 30))
            start = 0
            pages.calls.clear()
            # The previously recorded head is just outside this ceiling. A preview says so and writes nothing.
            argv = ["ci", "Sample/Garden", "--project", "garden", "--objective", "speed",
                    "--workflow", "checks.yml", "--lookback", "87"]
            read = ci.observe
            with patch.object(ci, "observe", lambda a: read(a, fetch)), patch.object(sys, "argv", argv), \
                    patch.object(sys, "stdout", StringIO()) as stdout:
                self.assertEqual(ci.main(), 0)
            short = json.loads(stdout.getvalue())["result"]
            self.assertEqual((short["gap"], short["recorded"], short["coverage"]["previous_head"], short["coverage"]["position"]),
                             (True, False, 100, None))
            # Every run that can be seen is read, not only the usual number.
            self.assertEqual((short["runs"], short["runs_omitted"], len(pages.calls)), (87, 100, 87))
            self.assertEqual(len(f("list", kind="measurement")), 30)
            pages.calls.clear()
            self.assertTrue(observe()["gap"])
            self.assertEqual(pages.calls, [])
            preview = observe(lookback=100)
            self.assertFalse(preview["gap"])
            self.assertEqual(preview["coverage"], dict(head=187, previous_head=100, position=88,
                                                      page_runs=100, lookback=100))
            self.assertEqual((preview["runs"], preview["limit"], preview["runs_omitted"]), (88, 30, 99))
            self.assertEqual((len(pages.calls), preview["failed"], preview["cached_attempts"]), (58, 1, 30))
            self.assertEqual(len(f("list", kind="measurement")), 30)
            recorded = observe(lookback=88, record=True)
            self.assertEqual((recorded["runs"], recorded["cached_attempts"]), (88, 88))
            self.assertEqual(recorded["outcome"]["guards"], {"failed": 1})
            repeat = observe(lookback=100, record=True)
            self.assertEqual((repeat["runs"], repeat["coverage"]["position"]), (30, 1))
            self.assertEqual(len(f("list", kind="measurement")), 118)
            self.assertEqual(calls, [30, 87, 30, 100, 88, 100])
            self.assertEqual(len(pages.calls), 58)

    def history(self, newest):
        """A host with one short successful run a minute, and everything that reads from it."""
        f, pages = self.controller(), Pages()
        begun = int(time.time()) - 86400

        def add(newest):
            for i in range(len(pages.runs) + 1, newest + 1):
                pages.runs.append(run(i, created_at=timestamp(begun + i * 60)))
                pages.jobs[i] = [job(i, i * 10, 50)]
        pages.runs, pages.jobs = [], {}
        add(newest)
        asked = []

        def fetch(path, kind, limit, *, fields):
            if kind != "workflow_runs":
                return pages(path, kind, limit, fields=fields)
            number = int(path.split("&page=")[1]) if "&page=" in path else 1
            asked.append(number)
            rows = sorted(pages.runs, key=lambda r: -r["id"])
            part = rows[(number - 1) * limit:number * limit]
            return part, len(rows) - len(part)
        env = patch.dict(os.environ, MW_HOME=str(f.home), MW_OPERATOR_HOME=str(f.home / "operator"))
        env.start()
        self.addCleanup(env.stop)

        def observe(fetch=fetch, **kw):
            return ci.observe(args(**dict(dict(limit=30, lookback=1000, record=True), **kw)), fetch)

        def alerts():
            return [a for a in f("health")["alerts"] if a[0].startswith(("observation_", "newest_could"))]
        return SimpleNamespace(f=f, pages=pages, add=add, asked=asked, fetch=fetch, observe=observe, alerts=alerts)

    def test_every_run_since_the_last_recorded_one_is_read_over_several_pages(self):
        h = self.history(30)
        self.assertEqual(h.observe()["runs"], 30)
        h.add(280)
        h.pages.runs[59].update(conclusion="failure")
        h.pages.jobs[60] = [job(60, 600, 50, "failure")]
        h.asked.clear()
        report = h.observe()
        self.assertEqual((report["gap"], report["runs"], report["coverage"]["position"], report["runs_omitted"]),
                         (False, 251, 251, 29))
        self.assertEqual(h.asked, [1, 2, 3] * 2)  # A second look shows that nothing moved in between.
        self.assertEqual(report["outcome"]["guards"], {"failed": 1})  # It is on the third page.
        self.assertEqual(len(h.f("list", kind="measurement")), 281)
        self.assertEqual(h.alerts(), [])

    def test_runs_that_move_while_they_are_read_are_read_again(self):
        h = self.history(30)
        h.observe()
        h.add(230)

        def moving(times):
            def fetch(path, kind, limit, *, fields):
                found = h.fetch(path, kind, limit, fields=fields)
                if "&page=2" in path and len(moved) < times:
                    moved.append(1)
                    h.add(len(h.pages.runs) + 1)
                return found
            moved = []
            return fetch
        with self.assertRaisesRegex(ci.Invalid, "ci_runs_changed_while_reading"):
            h.observe(moving(99))
        self.assertEqual(len(h.f("list", kind="measurement")), 30)
        self.assertEqual(h.alerts(), [["observation_failed", "speed", "ci_runs_changed_while_reading"]])
        newest = len(h.pages.runs)
        report = h.observe(moving(1))
        self.assertEqual((report["coverage"]["head"], report["runs"], report["gap"]), (newest + 1, newest + 1 - 29, False))
        self.assertEqual(h.alerts(), [])

    def test_a_gap_is_written_down_and_stops_nothing_after_it(self):
        h = self.history(30)
        h.observe()
        h.add(200)
        report = h.observe(lookback=100)
        self.assertEqual((report["recorded"], report["gap"], report["runs"], report["coverage"]["position"]),
                         (True, True, 100, None))
        seen = h.f("objective.result", id="speed")["observation"]
        self.assertEqual((seen["state"], [(g["after"], g["before"]) for g in seen["gaps"]]), ("gap", [(30, 101)]))
        self.assertEqual(h.alerts(), [["observation_gap", "speed"]])
        h.add(210)
        report = h.observe(lookback=100)
        self.assertEqual((report["recorded"], report["gap"], report["coverage"]["previous_head"]), (True, False, 200))
        self.assertEqual(h.alerts(), [])
        seen = h.f("objective.result", id="speed")["observation"]
        self.assertEqual((seen["state"], len(seen["gaps"])), ("complete", 1))  # What is missing stays on record.

    def test_a_recorded_run_that_is_gone_or_started_again_is_no_gap(self):
        h = self.history(40)
        h.observe()
        h.add(45)
        again = h.pages.runs.pop(39)
        report = h.observe()
        self.assertEqual((report["gap"], report["coverage"]["previous_head"], report["coverage"]["position"]), (False, 40, None))
        self.assertEqual(h.alerts(), [])
        # One that an older version recorded has no time. Then only the run itself proves the overlap.
        h.pages.runs.insert(39, again)
        h.observe()
        file, = (h.f.home / "operator/.ci-observe").glob("*.json")
        kept = json.loads(file.read_text())
        kept.pop("checksum")
        kept.pop("recorded_created")
        ci.save(file, dict(kept, checksum=ci.sha(ci.encode(kept))))
        h.pages.runs.pop()
        self.assertTrue(h.observe()["gap"])

    def test_a_run_that_never_ran_stops_nothing(self):
        h = self.history(30)
        for i, conclusion in ((28, "action_required"), (26, "stale")):
            h.pages.runs[i - 1].update(conclusion=conclusion)
            h.pages.jobs[i] = []
        report = h.observe()
        self.assertEqual((report["recorded"], report["jobs"], report["excluded"]["never_ran"], report["failed"]), (True, 28, 2, 0))
        h.add(31)
        h.pages.jobs[31] = []  # One that succeeded did run.
        with self.assertRaisesRegex(ci.Invalid, "run_without_jobs"):
            h.observe()

    def test_a_run_that_could_not_start_is_shown_until_one_starts_again(self):
        h = self.history(30)

        def broken(i, conclusion):
            h.add(i)
            h.pages.runs[i - 1].update(conclusion=conclusion)
            h.pages.jobs[i] = []
        # GitHub says it in two ways. Both mean that not one job began.
        for i, conclusion in ((31, "startup_failure"), (33, "failure")):
            with self.subTest(conclusion):
                broken(i, conclusion)
                broken(i + 1, "action_required")  # This one says nothing about it.
                report = h.observe()
                self.assertEqual((report["recorded"], report["excluded"]["could_not_start"], report["newest_could_not_start"]),
                                 (True, (i - 29) // 2, i))
                self.assertEqual(h.alerts(), [["newest_could_not_start", "speed", i]])
                # It has no duration. As a measurement it would leave the objective without a result for its whole window.
                self.assertEqual((report["outcome"]["state"], report["outcome"]["guards"]), ("measured", {"failed": 0}))
        h.add(35)
        report = h.observe()
        self.assertNotIn("newest_could_not_start", report)
        self.assertEqual((report["excluded"]["could_not_start"], h.alerts()), (2, []))
        # A gap does not hide it.
        broken(400, "startup_failure")
        h.observe(lookback=100)
        self.assertEqual(h.alerts(), [["observation_gap", "speed"], ["newest_could_not_start", "speed", 400]])
        self.assertEqual(h.f("objective.result", id="speed")["observation"]["newest_could_not_start"], 400)

    def test_a_page_that_stays_short_is_not_taken_for_everything(self):
        h = self.history(30)
        h.observe()
        h.add(280)

        def short(path, kind, limit, *, fields):
            part, more = h.fetch(path, kind, limit, fields=fields)
            return (part[:-10], more + 10) if "&page=2" in path else (part, more)
        with self.assertRaisesRegex(ci.Invalid, "ci_runs_changed_while_reading"):
            h.observe(short)
        self.assertEqual(h.observe()["runs"], 251)

    def test_a_run_from_the_same_second_as_the_recorded_one_is_still_read(self):
        h = self.history(40)
        h.observe()
        h.add(42)
        gone = h.pages.runs.pop(39)
        h.pages.runs[39].update(created_at=gone["created_at"])
        report = h.observe(limit=1)
        self.assertEqual((report["gap"], report["runs"], report["cached_attempts"]), (False, 2, 0))  # 42 and 41.

    def test_what_was_said_about_an_older_objective_is_not_shown_any_more(self):
        h = self.history(30)
        h.observe()
        h.add(31)
        h.pages.jobs[31] = []
        with self.assertRaises(ci.Invalid):
            h.observe()
        self.assertEqual([a[0] for a in h.alerts()], ["observation_failed"])
        h.f("objective.set", **dict(h.f.spec, target=50, expected=1))
        self.assertEqual(h.alerts(), [])
        self.assertNotIn("observation", h.f("objective.result", id="speed"))

    def test_a_reading_that_fails_is_shown_and_keeps_what_it_read(self):
        h = self.history(30)
        h.observe()
        h.add(50)
        good, h.pages.jobs[35] = h.pages.jobs[35], []
        with self.assertRaisesRegex(ci.Invalid, "run_without_jobs"):
            h.observe()
        self.assertEqual(h.alerts(), [["observation_failed", "speed", "run_without_jobs"]])
        seen = h.f("objective.result", id="speed")["observation"]
        self.assertEqual((seen["state"], seen["reason"], bool(seen["complete"])), ("failed", "run_without_jobs", True))
        self.assertEqual(len(h.f("list", kind="measurement")), 30)
        told = h.f("list", kind="objective_reading")
        with self.assertRaises(ci.Invalid):
            h.observe(record=False)  # A preview only tells whoever asked.
        self.assertEqual(h.f("list", kind="objective_reading"), told)
        h.pages.jobs[35] = good
        h.pages.calls.clear()
        report = h.observe()
        self.assertEqual((report["recorded"], report["gap"], len(h.pages.calls)), (True, False, 5))  # 31 to 35. The rest was kept.
        self.assertEqual(h.alerts(), [])
        # What is said about a reading has to fit it.
        event = dict(id="one-more", subject="one-more", release="one-more", source=SOURCE, cohort="ci", kind="failed",
                     amount=1, at=int(time.time()) - 60)
        for seen, events in ((dict(state="fine"), []), (dict(state="gap", after=1), []), (dict(state="failed"), []),
                             (dict(state="failed", reason="no good"), []), (dict(state="complete", reason="x"), []),
                             (dict(state="failed", reason="late"), [event]),
                             (dict(state="failed", reason="late", newest_could_not_start=3), [])):
            with self.subTest(seen):
                self.assertIn(h.f.fail("objective.record", id="speed", revision=1, events=events, observation=seen),
                              ("measurement_schema", "invalid_id"))

    def test_lookback_rejects_ambiguous_pages_and_cannot_waive_a_gap(self):
        pages = Pages()
        for change in (dict(lookback=1), dict(lookback=1001), dict(lookback=3, allow_gap=True, record=True)):
            with self.subTest(change=change), self.assertRaisesRegex(ci.Invalid, "lookback"):
                ci.observe(args(**change), pages)
        self.assertFalse(pages.calls)
        objective = dict(rev=1, standing=dict(seconds=604800), source=SOURCE)
        for extra, reason in [([], "missing_or_incomplete_runs"), ([run(5)], "invalid_or_unexpected_run"),
                              ([run(3, repository_id=42)], "invalid_or_unexpected_run")]:
            with self.subTest(extra=extra), self.assertRaisesRegex(ci.Invalid, reason):
                pages.runs = [run(5, conclusion="failure"), run(4)] + extra
                ci.sample(args(lookback=3), objective, dict(recorded_head=3), pages)
        pages.runs = pages.runs[:2]
        pages.omitted = 0
        report, _, _, _ = ci.sample(args(lookback=100), objective, dict(recorded_head=4), pages)
        self.assertEqual((report["runs"], report["coverage"]["page_runs"], report["gap"]), (2, 2, False))
