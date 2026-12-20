"""Compare protected full checks against identical exact-input cache challenges."""

import json
import os
import platform
import resource
import statistics
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from helper import Factory


class Benchmark(unittest.TestCase):
    def test_measurement(self):
        f = Factory()
        self.addCleanup(f.close)
        times = {}
        results = {}
        starts = {}
        start_cpu = resource.getrusage(resource.RUSAGE_CHILDREN)

        def measure(stage, op, **args):
            start = time.monotonic()
            try:
                return f(op, **args)
            finally:
                times.setdefault(stage, []).append(time.monotonic() - start)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def git(*args):
                return subprocess.check_output(
                    [
                        "git",
                        "-C",
                        root,
                        "-c",
                        "core.hooksPath=/dev/null",
                        "-c",
                        "user.name=Benchmark",
                        "-c",
                        "user.email=b@localhost",
                        *args,
                    ],
                    text=True,
                ).strip()

            git("init", "-b", "main")
            (root / "shared.py").write_text("COUNT = 420\n")
            (root / "client.py").write_text("from shared import COUNT\n")
            git("add", ".")
            git("commit", "-m", "baseline")
            # External evaluator exercises both modules. Fixed CPU work distinguishes long and short jobs.
            check = "from client import COUNT; assert COUNT==420; import hashlib; hashlib.pbkdf2_hmac('sha256',b'latency',b'local',480000); print('contract confirmed')"
            plans = [
                dict(
                    id="quick",
                    argv=["python3", "-c", "import client;print('loaded')"],
                    cases=["loaded"],
                    cwd="code",
                ),
                dict(id="expensive", argv=["python3", "-c", check], cases=["contract confirmed"], cwd="code"),
            ]
            f("project.adopt", id="bench", repos=dict(code=str(root)), policy=dict(checks=plans))
            t = f(
                "ticket.submit",
                title="Observe repeated edits",
                project="bench",
                scope=["code/**"],
                authorized=True,
                acceptance=["preserve count"],
                verification={"preserve count": ["expensive"]},
            )
            slot = measure("admission", "claim", ticket=t["id"])
            params = dict(ticket=t["id"], attempt=slot["id"])
            workspace = measure("checkout", "git.prepare", **params)
            folder = Path(workspace["paths"]["code"])
            previous = None
            for text, ok in [
                ("COUNT = 420 # first", True),
                ("COUNT = 421", False),
                ("COUNT = 420 # revised", True),
            ]:
                (folder / "shared.py").write_text(text + "\n")
                for _ in range(2):
                    self.assertFalse(measure("edit", "check.edit", attempt=slot["id"])["findings"])
                candidate = measure("commit", "git.commit", **params)["id"]
                if previous:
                    self.assertEqual(f.fail("git.land", candidate=previous), "superseded")
                for mode in ("full", "reuse"):
                    for i in range(2):
                        r = measure(mode, "check.run", candidate=candidate, fresh=(mode == "full" or i == 0))
                        starts[mode] = starts.get(mode, 0) + (not r["cached"])
                        results.setdefault(mode, []).append(r["passed"])
                        self.assertEqual(r["passed"], ok, r)
                        self.assertEqual([s["rule"] for s in r["tests"]], ["quick", "expensive"])
                previous = candidate
            self.assertEqual(results["full"], results["reuse"])
            self.assertLess(starts["reuse"], starts["full"])
            measure("push_local", "git.land", candidate=candidate)
            release = measure("promotion", "release.run", candidate=candidate)
            self.assertEqual(release["state"], "active")
            self.assertEqual(f("release.readback", release=release["id"]), release["receipt"])
        cpu = resource.getrusage(resource.RUSAGE_CHILDREN)
        stats = {}
        for kind, rows in times.items():
            stats[kind] = dict(
                count=len(rows),
                median=statistics.median(rows),
                tail_max=max(rows),
                variance=statistics.pvariance(rows),
                samples=rows,
            )
        proofs = f("list", kind="verification")
        report = dict(
            host=platform.platform(),
            cpus=os.cpu_count(),
            argv_timings_seconds=stats,
            paid_jobs=0,
            external_charges=0,
            model_calls=0,
            slots=1,
            wall_ci=sum(r["seconds"] for r in proofs),
            context_bytes=(f.home / "artifacts" / slot["context"]).stat().st_size,
            verified_runs=len(proofs),
            starts=starts,
            verdicts=results,
            seeded_failures=results["full"].count(False),
            unexpected_failures=0,
            queue_s=slot["started"] - t["created"],
            storage_bytes=sum(x.stat().st_size for x in f.home.rglob("*") if x.is_file()),
            cli_process_peak_rss=cpu.ru_maxrss,
            cpu_s=cpu.ru_utime + cpu.ru_stime - start_cpu.ru_utime - start_cpu.ru_stime,
        )
        print("BENCH", json.dumps(report))
