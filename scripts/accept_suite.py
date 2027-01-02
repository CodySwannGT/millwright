"""Run an installed unittest selection and account for each discovered case.

With more than one job, each test module runs in its own process (as hosted CI does), and the
parent merges the shard reports into one standard unittest log and result. The parent still owns
the exact case inventory: every discovered case must be reported once by the shards, or the run
fails, whatever the shards print.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
import stat
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings

JOBS = "MW_ACCEPT_JOBS"
AFTER = "MW_ACCEPT_EXCLUSIVE_AFTER"  # a path written when concurrent host work has finished
PATIENCE = "MW_ACCEPT_EXCLUSIVE_PATIENCE"  # seconds to wait for it; if it never appears the exclusive modules fail as not run
# After the marker appears, the exclusive modules wait until it is this old (#435). The release proves the order
# from file times with a few seconds of slack; without the wait a right order could be refused.
SETTLE_S = 10.0
# accept.py's own wall-clock start. The release dates each module as accepted.log's birth plus the module clock, so
# that figure trails the real start by everything before the clock starts (install, discovery, a load wait). The wait
# is measured on the same terms: anchor plus the module clock (#435, #477).
ANCHOR = "MW_ACCEPT_ANCHOR"
PROOF_WAIT_MAX_S = 60.0  # beyond the settle and the setup the proof does not see: a marker dated further ahead is refused by the release anyway


def inventory(test):
    if isinstance(test, unittest.TestSuite):
        for child in test:
            yield from inventory(child)
    else:
        yield test


def ceiling():
    """The 1-minute load above which no further module starts while another is still running."""
    return float(os.environ.get("MW_ACCEPT_MAX_LOAD", os.cpu_count() or 1))  # same default as accept.py


def marker(path, deadline):
    """The marker's stat once it is a regular file, observed before the monotonic deadline; None if it never was."""
    while time.monotonic() < deadline:
        try:
            # The path itself must be a regular file: a symlink to one does not count.
            seen = os.stat(path, follow_symlinks=False)
        except FileNotFoundError:
            seen = None
        # Read the clock after the stat: a stat that ends past the deadline does not count either.
        left = deadline - time.monotonic()
        if left <= 0:
            break
        if seen is not None and stat.S_ISREG(seen.st_mode):
            return seen
        time.sleep(min(2.0, left))
    return None  # A marker first seen after the deadline does not count.


def settle(mtime, now=time.time, sleep=time.sleep):
    """Wait until the marker is SETTLE_S old by the wall clock. A marker dated in the future waits SETTLE_S at most."""
    deadline = min(mtime, now()) + SETTLE_S
    while (left := deadline - now()) > 0:
        sleep(left)


def settle_on_proof(anchor, origin_ns, mtime, mono_ns=time.monotonic_ns, sleep=time.sleep, now=time.time):
    """Wait until anchor plus the module clock is SETTLE_S past the marker.

    The proof's clock trails the wall clock by the setup it does not see (install, discovery, the preflight
    load wait, up to 600 s). That lag is always waited out in full; only a marker dated beyond it is capped,
    at PROOF_WAIT_MAX_S more."""
    def proof():
        return anchor + (mono_ns() - origin_ns) / 1e9
    def behind():
        return mtime + SETTLE_S - proof()
    lag = max(0.0, now() - proof())
    limit = mono_ns() + int((SETTLE_S + lag + PROOF_WAIT_MAX_S) * 1e9)
    while (left := behind()) > 0 and (cap := (limit - mono_ns()) / 1e9) > 0:
        sleep(min(left, cap))


def exclusive_patience(env):
    value = env.get(PATIENCE, "1800")
    try:
        seconds = float(value)
    except ValueError:
        seconds = math.nan
    if not math.isfinite(seconds) or not 0 < seconds <= 86400:
        raise ValueError(PATIENCE + " must be a number of seconds above 0 and at most 86400")
    return seconds


def jobs():
    value = os.environ.get(JOBS)
    if value is None:
        return max(1, min(8, os.cpu_count() or 1))  # same default as accept.py
    if not value.isdigit() or int(value) < 1:
        raise ValueError(JOBS + " must be a positive integer")
    return int(value)


class Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed.append(test)


class Placeholder:
    """Stands in for a shard's failed test, class fixture or subtest when the parent prints errors."""

    failureException = AssertionError

    def __init__(self, description):
        self.description = description

    def id(self):
        return self.description

    def __str__(self):
        return self.description

    def shortDescription(self):
        return None


class Shards(unittest.TestSuite):
    """The selected cases, run as one child process per module."""

    def __init__(self, cases, groups, jobs, limit, env, after=None, patience=None, anchor=None):
        super().__init__(cases)
        self.groups, self.jobs, self.env = groups, jobs, env
        self.after, self.patience, self.anchor = after, patience, anchor
        self.limit, self.peak = limit, 0
        self.exclusive = None
        self.timings = [None] * len(groups)

    def run(self, result, debug=False):
        known = {}
        exclusive = set()
        for case in inventory(self):
            known[case.id()] = case
            if getattr(type(case), "requires_exclusive_executor", False) is True:
                exclusive.add(type(case).__module__)
        # Timing-sensitive cases fail falsely when the host is oversubscribed (1.40.20: load 120 on 18 CPUs).
        # A module starts only while the load is under the ceiling, unless nothing else is running.
        limit, gate, running = self.limit, threading.Lock(), [0]

        # One monotonic origin for all modules. Only time after a pool worker
        # picks up the module can be attributed to the admission gate.
        origin = time.monotonic_ns()

        def admit():
            waits = 0
            while True:
                with gate:
                    if running[0] == 0 or os.getloadavg()[0] < limit:
                        running[0] += 1
                        self.peak = max(self.peak, running[0])
                        return time.monotonic_ns() - origin, waits
                waits += 1
                time.sleep(2)

        def leave():
            with gate:
                running[0] -= 1
                return time.monotonic_ns() - origin

        with tempfile.TemporaryDirectory(prefix="mw-accept-") as tmp:
            trace = self.env.get("MW_TRACE")

            def shard(item, queued):
                picked = time.monotonic_ns() - origin
                index, (module, path, selectors) = item
                report = Path(tmp) / f"{index}.json"
                env = dict(self.env, PYTHONPATH=os.pathsep.join(
                    p for p in (path, self.env.get("PYTHONPATH")) if p))
                # The release's marker belongs to the release; no test module may read or write it.
                env.pop(AFTER, None)
                env.pop(PATIENCE, None)
                if trace:
                    env["MW_TRACE"] = str(Path(tmp) / f"{index}.trace")
                ready = time.monotonic_ns() - origin
                started, waits = admit()
                try:
                    proc = subprocess.run(
                        [sys.executable, "-B", __file__, "--shard", str(report), *selectors],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
                finally:
                    ended = leave()
                self.timings[index] = dict(module=module, queued_ns=queued, picked_ns=picked, ready_ns=ready,
                                           start_ns=started, end_ns=ended, waits=waits)
                return module, proc, report

            def collect(outcome):
                module, proc, report = outcome
                result.stream.write(proc.stdout.decode(errors="replace"))
                result.stream.flush()
                self.merge(result, known, module, proc, report)

            # A shared executor can be busy even on a quiet host. Keep module fixtures
            # intact and use the same child, deadlines and result checks in both phases.
            parallel, alone = [], []
            for index, group in enumerate(self.groups):
                (alone if group[0] in exclusive else parallel).append((index, group))
            # A release may start acceptance while other host work (the Linux check) is still running.
            # Then the exclusive modules run last, alone, once that work has written its marker.
            after = self.after
            if not after:
                for item in alone:
                    collect(shard(item, time.monotonic_ns() - origin))
            with ThreadPoolExecutor(max_workers=self.jobs) as pool:
                tasks = [pool.submit(shard, item, time.monotonic_ns() - origin) for item in parallel]
                for job in as_completed(tasks):
                    collect(job.result())
            if after and alone:
                patience = self.patience
                begun = time.monotonic()
                seen = marker(after, begun + patience)
                arrived = seen is not None
                if arrived:
                    if self.anchor is None:
                        settle(seen.st_mtime)
                    else:
                        settle_on_proof(self.anchor, origin, seen.st_mtime)
                # Wall-clock times let the release check the order independently: the marker, then
                # the end of its host work (its own logs), then the first exclusive module.
                self.exclusive = dict(after=after, arrived=arrived, waited_s=round(time.monotonic() - begun, 1),
                                      modules=sorted(group[0] for _, group in alone),
                                      marker_mtime=seen.st_mtime if arrived else None,
                                      started_at=time.time() if arrived else None)
                if not arrived:
                    # Fail closed: without the marker the host may still be busy, so these modules do not run.
                    for index, (module, _, _) in alone:
                        result.errors.append((Placeholder(f"module {module}"),
                                              f"Not run: {after} did not appear within {patience:g} s"))
                else:
                    for item in alone:
                        collect(shard(item, time.monotonic_ns() - origin))
            if trace:
                # One trace in the parent's module order, whatever order the shards finished in.
                with open(trace, "ab") as out:
                    for index in range(len(self.groups)):
                        part = Path(tmp) / f"{index}.trace"
                        if part.exists():
                            out.write(part.read_bytes())
        return result

    def merge(self, result, known, module, proc, report):
        if proc.returncode not in (0, 1) or not report.exists():
            result.errors.append((Placeholder(f"module {module}"),
                                  f"Shard exited {proc.returncode} without a report"))
            return
        data = json.loads(report.read_bytes())
        # Exit 1 also signals a normal unittest failure. A passing report cannot
        # explain it, even if all the bytes reached disk before the shard failed.
        if proc.returncode and not (data["errors"] or data["failures"] or data["unexpectedSuccesses"]):
            result.errors.append((Placeholder(f"module {module}"),
                                  f"Shard exited {proc.returncode} after reporting success"))

        def case(name):
            if name not in known:
                raise ValueError("Shard reported an unselected case: " + name)
            return known[name]

        result.testsRun += data["run"]
        for name in data["passed"]:
            result.passed.append(case(name))
        for name, reason in data["skipped"]:
            result.skipped.append((case(name), reason))
        for kind in ("errors", "failures", "expectedFailures"):
            for description, text in data[kind]:
                getattr(result, kind).append((Placeholder(description), text))
        for description in data["unexpectedSuccesses"]:
            result.unexpectedSuccesses.append(Placeholder(description))
        if hasattr(result, "collectedDurations"):
            for description, elapsed in data["durations"]:
                result.collectedDurations.append((description, elapsed))


VALUED = {"-s", "--start-directory", "--durations"}
FLAGS = {"-v", "--verbose"}


def names(selectors):
    """The test names given, or None when an option could change what a shard selects or prints."""
    found, rest = [], list(selectors)
    if rest[:1] == ["discover"]:
        rest = rest[1:]
    while rest:
        token = rest.pop(0)
        if token in VALUED and rest:
            rest.pop(0)
        elif token in FLAGS:
            continue
        elif token.startswith("-"):
            return None
        else:
            found.append(token)
    return found


def groups(selected, selectors):
    """One shard per module: the whole module after discovery, else the given selectors for it."""
    chosen = names(selectors)
    if chosen is None or (selectors[:1] == ["discover"] and chosen):
        return None
    modules = {}
    for case in selected:
        module = type(case).__module__
        path = str(Path(sys.modules[module].__file__).resolve().parent)
        modules.setdefault(module, [path, [], 0])[2] += 1
    if selectors[:1] == ["discover"]:
        for module, entry in modules.items():
            entry[1] = [module]
    else:
        for selector in chosen:
            name = selector.partition(".")[0]
            if name not in modules:
                return None
            modules[name][1].append(selector)
    order = sorted(modules.items(), key=lambda item: -item[1][2])
    return [(module, path, ["-v", *chosen]) for module, (path, chosen, _) in order]


class Runner(unittest.TextTestRunner):
    resultclass = Result
    selectors = ()
    after = patience = anchor = None

    def run(self, test):
        # A suite normally discards each child after use. Capture the exact selection first.
        # setUp may store an unrelated value in self.id. Keep the original
        # objects alive and associate results with their pre-run identities.
        selected = list(inventory(test))
        names = {id(case): case.id() for case in selected}
        expected = sorted(names.values())
        if not expected or len(selected) != len(set(expected)):
            raise ValueError("Empty or duplicate acceptance case inventory")
        count, limit = self.limits
        plan = groups(selected, list(self.selectors)) if count > 1 else None
        sharded = bool(plan and len(plan) > 1)
        if self.after and not sharded:
            # Only the sharded runner can hold the exclusive modules back until the marker appears.
            raise ValueError(AFTER + " needs a sharded run with more than one module")
        if sharded:
            test = Shards(selected, plan, count, limit, dict(os.environ), self.after, self.patience, self.anchor)
        result = super().run(test)
        result.execution = dict(jobs=count, ceiling=limit, sharded=sharded, peak=test.peak if sharded else 1)
        if self.anchor is not None:
            result.execution["anchor"] = self.anchor  # the start the exclusive wait was measured from (#477)
        if sharded:
            result.execution["modules"] = test.timings
            if test.exclusive is not None:
                result.execution["exclusive"] = test.exclusive
        if result.wasSuccessful():
            passed = sorted(names[id(case)] for case in result.passed)
            skipped = sorted(names[id(case)] for case, _ in result.skipped)
            if (not result.passed or result.testsRun != len(expected)
                    or sorted(passed + skipped) != expected or result.expectedFailures):
                raise ValueError("Incomplete acceptance case inventory")
            result.report = dict(passed=passed, skipped=skipped)
        return result


class ShardRunner(unittest.TextTestRunner):
    """Run one module and write a structured report. The parent prints the only summary."""

    resultclass = Result
    report = None

    def run(self, test):
        selected = list(inventory(test))
        names = {id(case): case.id() for case in selected}
        result = self._makeResult()
        unittest.registerResult(result)
        with warnings.catch_warnings():
            if self.warnings:
                warnings.simplefilter(self.warnings)
            result.startTestRun()
            try:
                test(result)
            finally:
                result.stopTestRun()
        self.stream.flush()

        def name(case):
            return names.get(id(case)) or str(case)

        data = dict(
            run=result.testsRun,
            passed=[names[id(case)] for case in result.passed],
            skipped=[[names[id(case)], reason] for case, reason in result.skipped],
            unexpectedSuccesses=[result.getDescription(case) for case in result.unexpectedSuccesses],
            durations=[[d, e] for d, e in getattr(result, "collectedDurations", [])],
        )
        for kind in ("errors", "failures", "expectedFailures"):
            data[kind] = [[result.getDescription(case), text] for case, text in getattr(result, kind)]
        with Path(self.report).open("x") as f:
            json.dump(data, f)
        return result


def shard(report, selectors):
    ShardRunner.report = report
    program = unittest.main(module=None, argv=["unittest", *selectors], testRunner=ShardRunner, exit=False)
    return 0 if program.result.wasSuccessful() else 1


def main(output, policy, selectors):
    if policy not in ("complete", "local"):
        raise ValueError("Unknown acceptance policy")
    execution = None
    if selectors[:1] == ["--execution"]:
        execution, selectors = Path(selectors[1]), selectors[2:]
    Runner.limits = jobs(), ceiling()
    Runner.selectors = tuple(selectors)
    # The release's marker settings never reach a test module: take them out before discovery imports any.
    after, patience = os.environ.pop(AFTER, None), os.environ.pop(PATIENCE, None)
    anchor = os.environ.pop(ANCHOR, None)
    Runner.after = Runner.patience = Runner.anchor = None  # One-shot: a later call without the setting runs in the old order.
    if anchor is not None:
        value = float(anchor)
        if not math.isfinite(value) or value <= 0:
            raise ValueError(ANCHOR + " must be a positive wall-clock time")
        Runner.anchor = value
    if after:
        if not os.path.isabs(after):
            raise ValueError(AFTER + " must be an absolute path")
        Runner.after, Runner.patience = after, exclusive_patience({PATIENCE: patience} if patience else {})
    program = unittest.main(module=None, argv=["unittest", *selectors], testRunner=Runner, exit=False)
    if execution:
        with execution.open("x") as f:
            json.dump(program.result.execution, f)
    if not program.result.wasSuccessful():
        return 1
    report = program.result.report
    if policy == "complete" and report["skipped"]:
        raise ValueError("Prepared acceptance skipped required tests")
    with Path(output).open("x") as f:
        json.dump(report, f, sort_keys=True, indent=2)
    return 0


if __name__ == "__main__":
    # Match python -m unittest. Do not import helpers from the build checkout.
    if not sys.flags.safe_path:
        sys.path[0] = str(Path.cwd())
    if sys.argv[1:2] == ["--shard"]:
        sys.exit(shard(sys.argv[2], sys.argv[3:]))
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3:]))
