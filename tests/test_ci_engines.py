"""`millwright ci baseline` and `ci observe` in Rust against the Python scripts they port (#234).

Each case runs the installed command twice on twin copies of the same controller and operator
home: once as the scripts (`MW_ENGINE=python`) and once in Rust. A stand-in `gh` answers from the
same pages and logs every call. Output, exit status, the calls (with the `--jq` projection, byte for
byte), the private cache and the recorded measurements must be identical. Only `cutoff`, which
reads the clock, may differ by a few seconds.

The port reproduces CPython 3.14 (argparse's messages and help among them), so both sides run with
Python 3.14 first on PATH: MW_PYTHON314 names it, or python3 already is 3.14. Without one the test
fails rather than compare with another version's text.
"""
from datetime import datetime, timezone
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
import unittest

from helper import BIN, Factory, reproduced_python
from test_control import repo

SOURCE = "github-actions:sample/garden:checks.yml"


FAKE_GH = r'''#!/usr/bin/env python3
import json, os, re, sys
world = json.loads(open(os.environ["FAKE_GH_WORLD"]).read())
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "env": [os.environ.get(k) for k in
              ("GH_PROMPT_DISABLED", "GH_NO_UPDATE_NOTIFIER", "GH_DEBUG", "MW_HOME")]}) + "\n")
path = sys.argv[6]
if path in world.get("fail", []):
    sys.exit(1)
if path in world.get("raw", {}):
    sys.stdout.write(world["raw"][path])
    sys.exit(0)
per_page = int(re.search(r"per_page=(\d+)", path).group(1))
m = re.search(r"/runs/(\d+)/attempts/", path)
if m:
    rows = world["jobs"].get(m.group(1), [])
    total = len(rows) + world.get("more_jobs", 0)
else:
    start = world.get("start", 0)
    number = int((re.search(r"[?&]page=(\d+)&per_page", path) or re.search(r"page=(\d+)", "page=1")).group(1))
    first = start + (number - 1) * per_page
    rows = world["runs"][first:first + per_page - (world.get("short", 0) if number > 1 else 0)]
    total = len(world["runs"]) - start + world.get("more_runs", 0)
print(json.dumps({"total_count": total, "kind": "array", "rows": rows}))
'''


def stamp(n):
    return datetime.fromtimestamp(n, timezone.utc).isoformat().replace("+00:00", "Z")


def run(rid, **changes):
    return dict(dict(id=rid, run_attempt=1, repo="Sample/Garden", repository_id=33, status="completed",
                     conclusion="success", updated_at="2026-01-01T12:00:00Z",
                     path=".github/workflows/checks.yml"), **changes)


def job(rid, jid, seconds, conclusion="success", *, age=90, **changes):
    end = int(time.time()) - age
    return dict(dict(id=jid, run_id=rid, run_attempt=1, created_at=stamp(end - seconds - 2),
                     started_at=stamp(end - seconds), completed_at=stamp(end), conclusion=conclusion,
                     status="completed", labels=["linux"]), **changes)


CLOCKED = {"cutoff", "start_exclusive", "end_inclusive", "updated"}


def clocked(a, b):
    """(key, a, b) for each number the controller or the command took from the clock."""
    if isinstance(a, dict) and isinstance(b, dict):
        for k in a.keys() & b.keys():
            if k in CLOCKED and type(a[k]) is int and type(b[k]) is int and a[k] != b[k]:
                yield k, a[k], b[k]
            else:
                yield from clocked(a[k], b[k])
    elif isinstance(a, list) and isinstance(b, list):
        for x, y in zip(a, b):
            yield from clocked(x, y)


def scrub(v):
    if isinstance(v, dict):
        return {k: 0 if k in CLOCKED else scrub(x) for k, x in v.items()}
    if isinstance(v, list):
        return [scrub(x) for x in v]
    return v


class Twins(unittest.TestCase):
    """Run one command in both engines on copies of `self.state`, keep the Python copy."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(FAKE_GH)
        (bin_dir / "gh").chmod(0o755)
        python = reproduced_python()
        if python is None:
            self.fail("needs Python 3.14, the version the port reproduces: set MW_PYTHON314")
        self.path = f"{bin_dir}:{python}:{os.environ['PATH']}"
        self.state = self.root / "state"
        self.state.mkdir()
        (self.state / "operator").mkdir(mode=0o700)
        self.world = dict(runs=[], jobs={})
        self.n = 0

    def engine(self, engine, argv, columns=None):
        self.n += 1
        side = self.root / f"{self.n}-{engine}"
        shutil.copytree(self.state, side, symlinks=True)
        world = side / "world.json"
        world.write_text(json.dumps(self.world))
        log = side / "gh.log"
        env = dict(PATH=self.path, HOME=str(side), MW_HOME=str(side / "home"),
                   MW_OPERATOR_HOME=str(side / "operator"), FAKE_GH_WORLD=str(world), FAKE_GH_LOG=str(log))
        if engine == "python":
            env["MW_ENGINE"] = "python"
        if columns is not None:
            env["COLUMNS"] = str(columns)
        p = subprocess.run([BIN, "ci", *argv], capture_output=True, env=env, timeout=300)
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        for c in calls:
            c["env"][3] = c["env"][3] and c["env"][3].replace(str(side), "SIDE")
        cache = sorted((f.name, f.read_bytes(), f.stat().st_mode & 0o777)
                       for f in (side / "operator/.ci-observe").glob("*")) if (side / "operator/.ci-observe").exists() else []
        return side, p, calls, cache

    def measurements(self, side):
        if not (side / "home").exists():
            return None
        p = subprocess.run([BIN, "rpc"], input=json.dumps(dict(schema=1, op="list", args=dict(kind="measurement"))),
                           capture_output=True, text=True, env=dict(os.environ, MW_HOME=str(side / "home")))
        return json.loads(p.stdout)["result"]

    def same(self, argv, columns=None):
        began = time.time()
        py_side, py, py_calls, py_cache = self.engine("python", argv, columns)
        rs_side, rs, rs_calls, rs_cache = self.engine("rust", argv, columns)
        # Each side reads the clock once while it runs, so the two readings lie at most the time
        # both runs took apart. A slow machine reading many pages needs more than a few seconds.
        slack = 5 + math.ceil(time.time() - began)
        label = " ".join(argv)
        self.assertEqual(rs.returncode, py.returncode, label)
        rs_out = rs.stdout
        if py.stdout.startswith(b"{"):
            # Values read from the clock may differ by a few seconds; everything else byte for byte.
            for key, a, b in clocked(json.loads(py.stdout), json.loads(rs.stdout)):
                self.assertLessEqual(abs(a - b), slack, (label, key))
                rs_out = rs_out.replace(f'"{key}": {b}'.encode(), f'"{key}": {a}'.encode())
        self.assertEqual(rs_out.decode(), py.stdout.decode(), label)
        rs_m, py_m = self.measurements(rs_side), self.measurements(py_side)
        for key, a, b in clocked(py_m, rs_m):
            self.assertLessEqual(abs(a - b), slack, (label, key))
        self.assertEqual(scrub(rs_m), scrub(py_m), label)
        if py.stderr.startswith(b"Traceback"):
            self.assertTrue(rs.stderr.startswith(b"Traceback"), label)
        else:
            self.assertEqual(rs.stderr, py.stderr, label)
        self.assertEqual(rs_calls, py_calls, label)
        self.assertEqual(rs_cache, py_cache, label)
        shutil.rmtree(self.state)
        shutil.move(py_side, self.state)
        shutil.rmtree(rs_side)
        return json.loads(py.stdout) if py.stdout.startswith(b"{") else py.stdout.decode()


class Baseline(Twins):
    def test_arguments_help_and_refusals(self):
        self.world = dict(runs=[run(5)], jobs={"5": [job(5, 50, 10)]})
        cases = [[], ["-h"], ["--help"], ["-hh"], ["-hx"], ["-h=x"], ["--help=1"], ["-hh=1"],
                 ["a/b", "--help"], ["--limit", "x", "--help"], ["--help", "--limit", "x"],
                 ["work/repo", "--limit", "0"], ["work/repo", "--limit", "31"], ["work/..", "--limit", "3"],
                 ["work/repo?PRIVATE"], ["work/repo", "--PRIVATE"], ["work/repo", "--lim", "3"],
                 ["work/repo", "--limit"], ["work/repo", "--limit=", "2"], ["work/repo", "--limit=+2"],
                 ["work/repo", "--limit", " 2 "], ["work/repo", "--limit", "1_0"], ["work/repo", "--limit", "٣"],
                 ["work/repo", "--limit", "2_"], ["work/repo", "--limit", "-5"], ["--", "work/repo"],
                 ["work/repo", "--"], ["--", "--", "work/repo"], ["work/repo", "extra"], ["-5"],
                 ["a b/c"], ["-x y"], ["work/repo", "--limit", "9" * 60], ["Work/Repo-1", "--limit=3", "--limit", "1"],
                 ["-", "--limit", "1"], [""], ["work/repo", "--limit", "00000000000000000000000000000000000000000002"]]
        for argv in cases:
            with self.subTest(argv=argv):
                self.same(["baseline", *argv])
        for columns in (1, 10, 24, 40, 60, 79, 80, 81, 120, 300, "x", -4):
            with self.subTest(columns=columns):
                self.same(["baseline", "--help"], columns=columns)

    def test_a_sample_of_jobs_and_unreadable_pages(self):
        now = int(time.time())
        runs = [run(i, run_attempt=2 if i == 8 else 1, conclusion="failure" if i == 9 else "success")
                for i in range(12, 2, -1)]
        runs += [dict(id="x", run_attempt=1), dict(id=4, run_attempt=0)]
        jobs = {str(r["id"]): [job(r["id"], r["id"] * 10 + k, 10 + k * 7, labels=["linux", "big"][:k % 3])
                               for k in range(4)] for r in runs if isinstance(r["id"], int)}
        jobs["11"].append(dict(job(11, 119, 30, "cancelled"), runner_id=0, runner_group_id=0, runner_name="",
                               runner_group_name="", steps=[], started_at=job(11, 119, 30)["created_at"]))
        jobs["10"].append(dict(job(10, 109, 5, "skipped"), labels=[""]))
        jobs["8"].append(dict(job(8, 89, 5), run_attempt=2, created_at=stamp(now)))
        jobs["7"] = []
        jobs["6"].append(dict(job(6, 69, 5), completed_at="2026-01-01T00:00:00"))
        self.world = dict(runs=runs, jobs=jobs, more_runs=400, more_jobs=0,
                          fail=["/repos/work/build/actions/runs/5/attempts/1/jobs?page=1&per_page=100"],
                          raw={"/repos/work/build/actions/runs/4/attempts/1/jobs?page=1&per_page=100": "[1]"})
        for limit in (1, 3, 12, 30):
            with self.subTest(limit=limit):
                out = self.same(["baseline", "work/build", "--limit", str(limit)])
                self.assertTrue(out["ok"])
        self.world["fail"] = ["/repos/work/build/actions/runs?status=completed&exclude_pull_requests=true&per_page=5"]
        self.assertEqual(self.same(["baseline", "work/build", "--limit", "5"])["reason"], "github_actions_unavailable")
        for raw in ("", "nope", "[]", '{"rows": []}', '{"total_count": 1, "kind": "object", "rows": []}',
                    '{"total_count": 0, "kind": "array", "rows": [{}]}', '{"total_count": 1.0, "kind": "array", "rows": []}',
                    '{"total_count": 2, "kind": "array", "rows": [1]}'):
            self.world["raw"] = {"/repos/work/build/actions/runs?status=completed&exclude_pull_requests=true&per_page=2": raw}
            with self.subTest(raw=raw):
                self.same(["baseline", "work/build", "--limit", "2"])
        self.world = dict(runs=[run(3)], jobs={"3": [job(3, 30, 4, conclusion=["unhashable"])]})
        self.same(["baseline", "work/build", "--limit", "1"])


class Observe(Twins):
    def setUp(self):
        super().setUp()
        f = Factory(self.state / "home")
        repo(f.home / "seed", {"level": "1\n"})
        f("project.adopt", id="garden", repos={"seed": str(f.home / "seed")}, policy={"static_only": True})
        f("objective.set", id="speed", project="garden", metric="duration_seconds", direction="minimize",
          source=SOURCE, cohort="ci", denominator="jobs", window=0, min_sample=2, baseline=90, target=60,
          guardrails={"failed": 0}, privacy="scoped", stop="failure", freshness=604800,
          standing=dict(seconds=604800, statistic="p95"))
        f("objective.set", id="other", project="garden", metric="duration_seconds", direction="minimize",
          source="github-actions:sample/garden", cohort="ci", denominator="jobs", window=0, min_sample=2,
          baseline=90, target=60, guardrails={"failed": 0, "cancelled": 0}, privacy="scoped", stop="failure",
          freshness=604800, standing=dict(seconds=604800, statistic="p95"))

    def observe(self, *extra, repository="Sample/Garden", objective="speed", workflow="checks.yml"):
        argv = ["observe", repository, "--project", "garden", "--objective", objective, *extra]
        return self.same(argv + (["--workflow", workflow] if workflow else []))

    def test_arguments_and_bindings(self):
        self.world = dict(runs=[run(5)], jobs={"5": [job(5, 50, 10)]})
        for argv in ([], ["--help"], ["-hq"], ["Sample/Garden"], ["Sample/Garden", "--project", "garden"],
                     ["Sample/Garden", "--project", "garden", "--objective", "speed", "--allow-gap"],
                     ["Sample/Garden", "--project", "garden", "--objective", "speed", "--record=1"],
                     ["Sample/Garden", "--project", "garden", "--objective", "speed", "--limit", "0"],
                     ["Sample/Garden", "--project", "garden", "--objective", "speed", "--limit", "101"],
                     ["Sample/Garden", "--project", "garden", "--objective", "speed", "--limit", "9" * 50],
                     ["Sample/Garden", "--project", "garden", "--objective", "speed", "--lookback", "0"],
                     ["Sample/Garden", "--project", "garden", "--objective", "speed", "--lookback", "1001"],
                     ["Sample/Garden", "--project", "garden", "--objective", "speed", "--lookback", "5",
                      "--record", "--allow-gap"],
                     ["Sample/Garden.git", "--project", "garden", "--objective", "speed"],
                     ["Sample/Garden.", "--project", "garden", "--objective", "speed"],
                     ["Sample/Gar..den", "--project", "garden", "--objective", "speed"],
                     ["Sample/Garden", "--project", "gar..den", "--objective", "speed"],
                     ["Sample/Garden", "--project", "garden", "--objective", "missing"],
                     ["Sample/Garden", "--project", "elsewhere", "--objective", "speed"],
                     ["Sample/Garden", "--project", "garden", "--objective", "speed", "--workflow", "x.txt"],
                     ["Sample/Garden", "--project", "garden", "--objective", "speed", "--workflow", "different.yml"],
                     ["Sample/Garden", "--project", "garden", "--objective", "other"]):
            with self.subTest(argv=argv):
                self.same(["observe", *argv])
        for columns in (30, 80, 100):
            self.same(["observe", "--help"], columns=columns)

    def test_preview_record_cache_and_gaps(self):
        self.world = dict(runs=[run(5, conclusion="failure"), run(4)],
                          jobs={"5": [job(5, 50, 85, "failure"), job(5, 51, 0, "skipped"), job(5, 52, 0, "cancelled")],
                                "4": [job(4, 41, 0), job(4, 42, 45, age=750000)]}, more_runs=8)
        self.assertFalse(self.observe("--limit", "2")["result"]["recorded"])
        for _ in range(2):
            self.assertTrue(self.observe("--limit", "2", "--record")["result"]["recorded"])
        self.world["runs"] = [run(7), run(6)]
        self.world["jobs"] = {"6": [job(6, 60, 10)], "7": [job(7, 70, 10)]}
        self.assertTrue(self.observe("--limit", "2")["result"]["gap"])
        self.assertEqual(self.observe("--limit", "2", "--record")["reason"], "ci_gap_increase_limit_or_explicitly_allow_gap")
        self.assertTrue(self.observe("--limit", "2", "--record", "--allow-gap")["result"]["gap"])
        self.assertFalse(self.observe("--limit", "2")["result"]["gap"])

    def test_cancelled_before_jobs_retries_and_refusals(self):
        now = int(time.time())
        self.world = dict(runs=[run(9, conclusion="cancelled"), run(8, run_attempt=2), run(7)], more_runs=0,
                          jobs={"9": [], "7": [job(7, 70, 20, "timed_out")],
                                "8": [dict(job(8, 80, 10), run_attempt=2, created_at=stamp(now - 10)),
                                      dict(job(8, 81, 10), run_attempt=2, created_at=stamp(now - 10),
                                           started_at=stamp(now - 5000), completed_at=stamp(now - 4000)),
                                      dict(job(8, 82, 5), run_attempt=None)]})
        out = self.observe("--limit", "3", "--record")
        self.assertEqual(out["result"]["excluded"].get("cancelled_before_jobs"), 1)
        self.observe("--limit", "3", "--record")
        for change, rows in [
            ({"7": []}, None), ({"7": [job(10, 100, 20, "skipped")]}, None), ({"7": [job(10, 100, 20)]}, None),
            ({"7": [job(10, 100, -1, "timed_out")]}, None), ({"7": [job(10, 100, 5, "timed_out", completed_at=None)]}, None),
            ({"7": [job(10, 100, 5, "timed_out", status="in_progress")]}, None),
            ({"7": [job(10, 100, 5, "timed_out", run_id=3)]}, None), ({"7": [job(10, 100, 5, conclusion=["x"])]}, None),
            ({"7": [job(10, 100, 5, "timed_out"), job(10, 100, 5)]}, None), ({"7": [job(10, 100, 5)]}, "extra"),
            ({"7": [job(10, 101, 5, "timed_out", completed_at="2026-01-01T00:00:00")]}, None),
            ({"7": [job(10, 101, 5, "timed_out", started_at=stamp(now + 9000), completed_at=stamp(now + 9999))]}, None),
        ]:
            with self.subTest(change=change):
                self.world["runs"] = [run(10, conclusion="failure"), run(9, conclusion="cancelled")]
                self.world["jobs"] = dict(self.world["jobs"], **{"10": change["7"]})
                self.world["more_jobs"] = 1 if rows == "extra" else 0
                self.observe("--limit", "2")
        for runs in ([run(11, repo="Sample/Other")], [run(11, repository_id=99)], [run(11, status="queued")],
                     [run(11, conclusion=None)], [run(11, conclusion=[1])], [run(11, repo=None)], [run(11, run_attempt=0)],
                     [run(11, path=".github/workflows/other.yml")], [run(11), run(11)], [run(11, updated_at="never")],
                     [run(11, id="11")], []):
            with self.subTest(runs=runs):
                self.world["runs"] = runs
                self.world["jobs"] = {"11": [job(11, 110, 5)]}
                self.observe("--limit", "1")

    def test_lookback_through_the_recorded_head(self):
        self.world = dict(runs=[run(i, conclusion="failure" if i == 101 else "success") for i in range(187, 0, -1)],
                          start=87)
        self.world["jobs"] = {str(r["id"]): [job(r["id"], r["id"] * 10, 50, r["conclusion"])] for r in self.world["runs"]}
        self.observe("--limit", "30", "--lookback", "100", "--record")
        self.world["start"] = 0
        # The head is out of reach: every run that can be seen is recorded, with the gap.
        out = self.observe("--limit", "30", "--lookback", "87", "--record")["result"]
        self.assertTrue(out["gap"] and out["recorded"])
        self.world["start"] = 87
        self.observe("--limit", "30")
        self.observe("--limit", "30", "--lookback", "87")
        self.observe("--limit", "30", "--lookback", "100")
        self.observe("--limit", "30", "--lookback", "88", "--record")
        self.observe("--limit", "30", "--lookback", "100", "--record")

    def test_several_pages_runs_that_never_started_and_a_lost_head(self):
        now = int(time.time())
        made = lambda i: stamp(now - 100000 + i * 10)
        self.world = dict(runs=[run(i, created_at=made(i)) for i in range(400, 0, -1)])
        self.world["jobs"] = {str(r["id"]): [job(r["id"], r["id"] * 10, 50)] for r in self.world["runs"]}
        self.observe("--limit", "30", "--record")
        # 250 new runs: three pages through the head. Some never started or could not.
        new = [run(i, created_at=made(i)) for i in range(650, 400, -1)]
        for r in new[5:9]:
            r["conclusion"] = ("action_required", "stale", "startup_failure", "failure")[r["id"] % 4]
        self.world["runs"] = new + self.world["runs"]
        self.world["jobs"].update({str(r["id"]): [] if r in new[5:9] else [job(r["id"], r["id"] * 10, 50)]
                                   for r in new})
        out = self.observe("--limit", "30", "--lookback", "300", "--record")["result"]
        self.assertFalse(out["gap"])
        # The 250 new runs and the head recorded before them: the window reaches through it.
        self.assertEqual(out["runs"], 251)
        # The newest run that says whether runs can start could not.
        self.world["runs"] = [dict(run(660, created_at=made(660)), conclusion="startup_failure")] + self.world["runs"]
        self.world["jobs"]["660"] = []
        self.assertEqual(self.observe("--limit", "30", "--lookback", "300", "--record")["result"]
                         ["newest_could_not_start"], 660)
        # The head is gone, but a run made before it shows where the window reached.
        self.world["runs"] = [r for r in self.world["runs"] if r["id"] != 660]
        self.world["runs"] = [run(i, created_at=made(i)) for i in range(680, 660, -1)] + self.world["runs"]
        self.world["jobs"].update({str(i): [job(i, i * 10, 50)] for i in range(661, 681)})
        self.assertFalse(self.observe("--limit", "5", "--lookback", "300", "--record")["result"]["gap"])
        # A failure is recorded as such, and what was read before it is kept.
        self.world["runs"] = [run(i, created_at=made(i)) for i in range(700, 680, -1)] + self.world["runs"]
        self.world["jobs"].update({str(i): [job(i, i * 10, 50)] for i in range(682, 701)})
        self.world["fail"] = ["/repos/Sample/Garden/actions/runs/681/attempts/1/jobs?page=1&per_page=100"]
        self.assertEqual(self.observe("--limit", "5", "--lookback", "300", "--record")["reason"],
                         "github_actions_unavailable")
        self.world["fail"] = []
        self.world["jobs"]["681"] = [job(681, 6810, 50)]
        self.observe("--limit", "5", "--lookback", "300", "--record")
        # Runs that change between pages are read again, and refused when they never settle.
        self.world["runs"] = [run(i, created_at=made(i)) for i in range(950, 700, -1)] + self.world["runs"]
        self.world["jobs"].update({str(i): [job(i, i * 10, 50)] for i in range(701, 951)})
        self.world["short"] = 1
        self.assertEqual(self.observe("--limit", "5", "--lookback", "400", "--record")["reason"],
                         "ci_runs_changed_while_reading")
        self.world["short"] = 0
        self.observe("--limit", "5", "--lookback", "400", "--record")

    def test_a_damaged_cache_and_operator_home(self):
        self.world = dict(runs=[run(5)], jobs={"5": [job(5, 50, 10)]})
        self.observe("--limit", "1")
        cache = next((self.state / "operator/.ci-observe").glob("*.json"))
        original = cache.read_bytes()
        for damaged in (b"[]", b"[1]", b"\"x\"", b"{}", b"nope", b'{"a": 1, "a": 2}', b"{\"checksum\": 1}",
                        b"x" * (1024 * 1024 + 1)):
            with self.subTest(damaged=damaged[:20]):
                cache.write_bytes(damaged)
                self.observe("--limit", "1")
        cache.write_bytes(original)
        (self.state / "operator").chmod(0o755)
        self.observe("--limit", "1")
        (self.state / "operator").chmod(0o700)
        self.same(["observe", "Sample/Garden", "--project", "garden", "--objective", "speed", "--workflow", "checks.yml"])


if __name__ == "__main__":
    unittest.main()
