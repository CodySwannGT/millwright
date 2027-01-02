#!/usr/bin/env python3
"""Install an immutable feed in a new prefix and exercise only its public commands."""

import argparse
import hashlib
import json
import math
import os
import re
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODES = {
    "accept": ["discover", "-s", "tests", "-v"],
    "recovery": [
        "-v",
        "test_ops",
        "test_backup_concurrency",
        "test_ops_controls",
        "test_lisa",
        "test_ops_retirement",
        "test_restore_readback",
        "test_ops_boundary",
        "test_transfer",
        "test_worker_constraints.WorkerConstraints.test_lost_launch",
        "test_worker",
        "test_control.Control.test_J3",
        "test_signals.Routes.test_crash_after_receipt",
        "test_runtime.Runtime.test_service",
    ],
    "demo": [
        "-v",
        "test_delivery.Delivery.test_J1",
        "test_control.Control.test_J2",
        "test_control.Control.test_J3",
    ],
    "providers": [
        "-v",
        "test_signals",
        "test_runtime.Runtime.test_external_and_faults",
        "test_ops.Recovery.test_bitwarden_tls",
    ],
}


def compare_build(root, prepared, meta):
    """Permit a new commit ID after rebase only with the reviewed tree and parent."""
    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args], text=True).strip()

    prior = json.loads((prepared / "result.json").read_bytes())
    if prior["state"] != "built":
        raise ValueError("Expected a comparison build from dogfood --through build")
    if meta["dirty"] is not False or git("status", "--porcelain") or git("rev-parse", "HEAD") != meta["revision"]:
        raise ValueError("Acceptance requires the clean release revision")
    if git("rev-parse", "HEAD^{tree}") != prior["tree"] or git("show", "-s", "--format=%P", "HEAD") != prior["base"]:
        raise ValueError("Reviewed source tree or parent changed")
    digest = meta["sha256"]
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest) or prior["platform"] != digest:
        raise ValueError("Builds produced different packages")
    archive = prepared / "source" / "dist" / (digest + ".tar.gz")
    with archive.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != digest:
            raise ValueError("Comparison archive changed")
    return {k: prior[k] for k in ("ticket", "commit", "tree", "base", "platform")}



# A whole module, or one case as unittest names it. Classes are not selectable: a module is the unit.
SELECTOR = re.compile(r"test_[A-Za-z0-9_]+(\.[A-Za-z_][A-Za-z0-9_]*\.test[A-Za-z0-9_]*)?")


def selected(path):
    """A change-scoped run: unique test modules or cases, as unittest names them, read from a JSON list."""
    content = path.read_bytes()
    names = json.loads(content)
    if (not isinstance(names, list) or not names or len(set(names)) != len(names)
            or not all(isinstance(n, str) and SELECTOR.fullmatch(n) for n in names)):
        raise SystemExit("--only needs a non-empty JSON list of unique test modules or cases")
    return dict(selectors=names, sha256=hashlib.sha256(content).hexdigest())


def power():
    """The power source and charge on macOS, or None where it cannot be read."""
    if sys.platform != "darwin":
        return None
    try:
        text = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r"(\d+)%", text)
    if "Battery Power" not in text and "AC Power" not in text:
        return None
    return dict(ac="AC Power" in text, percent=int(found[1]) if found else 100)


def limits():
    """Normalize only the two settings shared by preflight and the installed runner."""
    cpus = os.cpu_count() or 1
    # Eight lanes with the ceiling at the CPU count ran 1.40.38's 1658 cases in 804 s on an idle 18-CPU host,
    # against 1312-1354 s at four lanes and three quarters, with no failures.
    count = os.environ.get("MW_ACCEPT_JOBS", str(min(8, cpus)))
    if not count.isdecimal() or int(count) < 1:
        raise ValueError("MW_ACCEPT_JOBS must be a positive integer")
    try:
        ceiling = float(os.environ.get("MW_ACCEPT_MAX_LOAD", cpus))
    except ValueError:
        ceiling = math.nan
    if not math.isfinite(ceiling) or ceiling < 0:
        raise ValueError("MW_ACCEPT_MAX_LOAD must be a finite nonnegative number")
    if os.environ.get("MW_ACCEPT_EXCLUSIVE_AFTER"):
        # Holding exclusive modules back until other host work ends needs the sharded runner.
        if int(count) < 2:
            raise ValueError("MW_ACCEPT_EXCLUSIVE_AFTER needs MW_ACCEPT_JOBS of at least 2")
        if not Path(os.environ["MW_ACCEPT_EXCLUSIVE_AFTER"]).is_absolute():
            raise ValueError("MW_ACCEPT_EXCLUSIVE_AFTER must be an absolute path")
        patience = os.environ.get("MW_ACCEPT_EXCLUSIVE_PATIENCE", "1800")
        try:
            seconds = float(patience)
        except ValueError:
            seconds = math.nan
        if not math.isfinite(seconds) or not 0 < seconds <= 86400:
            raise ValueError("MW_ACCEPT_EXCLUSIVE_PATIENCE must be a number of seconds above 0 and at most 86400")
    return int(count), ceiling


def main():
    arg = argparse.ArgumentParser()
    arg.add_argument("mode", choices=MODES)
    arg.add_argument("--feed", type=Path, default=ROOT / "dist")
    arg.add_argument("--evidence", type=Path)
    arg.add_argument("--prefix", type=Path)
    arg.add_argument("--prepared", type=Path, help="require a matching private dogfood build before acceptance")
    arg.add_argument("--only", type=Path, help="JSON list of test modules or cases to run instead of discovering all")
    a = arg.parse_args()
    if a.prepared and a.mode != "accept":
        arg.error("--prepared requires full acceptance")
    if a.only and a.mode != "accept":
        arg.error("--only selects from full acceptance")
    selection = selected(a.only) if a.only else None
    count, ceiling = limits()
    os.umask(0o077)
    start, wall = time.monotonic(), time.time()
    feed = a.feed.resolve()
    evidence = (a.evidence or ROOT / "target" / (a.mode + "-" + str(time.time_ns()))).resolve()
    evidence.mkdir(parents=True, exist_ok=False)
    meta = json.loads((feed / "stable.json").read_text())
    prepared = compare_build(ROOT, a.prepared, meta) if a.prepared else None
    print("Evidence", evidence, flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        prefix = a.prefix.resolve() if a.prefix else Path(tmp) / "platform"
        if prefix.exists():
            raise SystemExit("Use a new install prefix")
        install = [
            sys.executable,
            "-B",
            str(ROOT / "scripts/release.py"),
            "install",
            "--prefix",
            str(prefix),
            "--feed",
            str(feed),
            "--trust",
            str(feed / "trust.pem"),
        ]
        with (evidence / "install.json").open("wb") as out:
            subprocess.run(install, cwd=tmp, stdout=out, check=True)
        installed = json.loads((prefix / "install.json").read_bytes())
        if installed["versions"][installed["active"]] != meta:
            raise RuntimeError("Installed manifest differs from the acceptance input")
        package = (prefix / "current").resolve()
        exe = package / "bin/millwright"
        env = {
            k: os.environ[k]
            for k in ("HOME", "PATH", "TMPDIR", "LANG", "PLAYWRIGHT_BROWSERS_PATH", "DOCKER_CONTEXT", "USER", "USHR_TEST_RELEASE", "MW_WITHOUT_TOOLS")
            if k in os.environ
        }
        env.update(
            MW_SOURCE=str(ROOT),
            MW_BIN=str(exe),
            MW_TRACE=str(evidence / "trace.jsonl"),
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONPATH=str(package / "tests"),
        )
        if a.mode == "providers":
            for name in ("codex", "claude"):
                if not shutil.which(name):
                    raise SystemExit("Install " + name + " for native capability discovery")
                with (evidence / (name + ".txt")).open("wb") as out:
                    subprocess.run([name, "--version"], stdout=out, check=True, env=env)
                    subprocess.run(
                        [name, *(["exec"] if name == "codex" else []), "--help"],
                        stdout=out,
                        check=True,
                        env=env,
                    )
        # Keep launcher-only settings and credentials out of the suite's environment.
        env.update(MW_ACCEPT_JOBS=str(count), MW_ACCEPT_MAX_LOAD=str(ceiling))
        # A release that overlaps acceptance with other host work names the marker that work writes when done.
        for name in ("MW_ACCEPT_EXCLUSIVE_AFTER", "MW_ACCEPT_EXCLUSIVE_PATIENCE"):
            if os.environ.get(name):
                env[name] = os.environ[name]
        if os.environ.get("MW_ACCEPT_EXCLUSIVE_AFTER"):
            # The exclusive wait is measured on the release's own terms: this start plus the module clock (#435).
            env["MW_ACCEPT_ANCHOR"] = repr(wall)
        execution = Path(tmp) / "execution.json"
        cases = evidence / "cases.json"
        if selection:
            # A selection may hold no test that writes a trace. Start the trace empty, owned by this run, so
            # the run is always recorded; a trace that already exists is a reused evidence folder.
            os.close(os.open(evidence / "trace.jsonl", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        cmd = [sys.executable, "-B", str(ROOT / "scripts/accept_suite.py"), str(cases),
               "complete" if prepared else "local", "--execution", str(execution),
               *(["-v", *selection["selectors"]] if selection else MODES[a.mode])]
        if sys.version_info >= (3, 12):
            cmd.extend(["--durations", "10"])
        # Executor health first: timing-sensitive cases fail falsely on an overloaded host (1.40.17's J6
        # trial timed out at load 12-15 on 18 CPUs). Wait, bounded, for the host to settle, and record it.
        patience = float(os.environ.get("MW_ACCEPT_WAIT_SECONDS", 600))
        # A laptop on battery or nearly empty may sleep or shut down mid-run (1.40.21 slept for four hours).
        charge = float(os.environ.get("MW_ACCEPT_MIN_CHARGE", 20))

        def ready():
            supply = power()
            return os.getloadavg()[0] <= ceiling and (supply is None or (supply["ac"] and supply["percent"] >= charge))

        waited, settled = 0.0, ready()
        while not settled and waited < patience:
            print(f"Host load {os.getloadavg()[0]:.1f} (ceiling {ceiling:.1f}), power {power()}; "
                  "waiting before acceptance", flush=True)
            time.sleep(30)
            waited += 30
            settled = ready()
        preflight = dict(ceiling=ceiling, waited=waited, settled=settled, load_1m=round(os.getloadavg()[0], 2),
                         power=power())
        # Host load is evidence too: a timing-sensitive case that fails under contention should say so.
        load, done = [], threading.Event()

        def sample():
            while True:
                load.append([round(time.monotonic() - start), *(round(x, 2) for x in os.getloadavg())])
                if done.wait(30):
                    return

        sampler = threading.Thread(target=sample, daemon=True)
        sampler.start()
        try:
            with (evidence / "tests.log").open("w") as log, subprocess.Popen(
                cmd, cwd=package, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
            ) as proc:
                for line in proc.stdout:
                    print(line, end="", flush=True)
                    log.write(line)
                    log.flush()
                rc = proc.wait()
        finally:
            done.set()
            sampler.join()
        # The monotonic clock stops while the host sleeps; the wall clock does not.
        paused = max(0, round((time.time() - wall) - (time.monotonic() - start)))
        if paused > 60:
            print(f"Host was suspended for {paused} s during acceptance (sleep or a closed lid). Timing-sensitive "
                  "failures in this run are host interruptions, not product evidence.", file=sys.stderr, flush=True)
        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        data = dict(
            package=meta,
            compared_build=prepared,
            mode=a.mode,
            # A change-scoped run names exactly what it ran. Whoever reuses earlier results for the rest
            # must prove them separately; this run alone never claims the whole suite.
            scope="selected" if selection else ("full" if a.mode == "accept" else a.mode),
            selection=selection,
            command=cmd,
            host=os.uname().sysname,
            arch=os.uname().machine,
            start=int(time.time() - (time.monotonic() - start)),
            elapsed=time.monotonic() - start,
            child_cpu=usage.ru_utime + usage.ru_stime,
            maxrss=usage.ru_maxrss,
            exit_code=rc,
            cpus=os.cpu_count(),
            jobs=os.environ.get("MW_ACCEPT_JOBS"),
            preflight=preflight,
            paused_seconds=paused,
            power=power(),
            load=dict(samples=load, max_1m=max(x[1] for x in load), mean_1m=round(sum(x[1] for x in load) / len(load), 2)),
            trace_sha256=hashlib.sha256((evidence / "trace.jsonl").read_bytes()).hexdigest(),
        )
        if execution.exists() or rc == 0:
            actual = json.loads(execution.read_bytes())
            if (type(actual["jobs"]) is not int or actual["jobs"] != count
                    or type(actual["ceiling"]) is not float or actual["ceiling"] != ceiling
                    or type(actual["sharded"]) is not bool or type(actual["peak"]) is not int
                    or not 1 <= actual["peak"] <= (count if actual["sharded"] else 1)):
                raise RuntimeError("Installed acceptance reported inconsistent scheduling")
            if "modules" in actual:
                data["module_timing"] = actual.pop("modules")
            data["execution"] = actual
        if rc == 0:
            content = cases.read_bytes()
            report = json.loads(content)
            if selection:
                # Every requested name must have run: a module with no tests, or a case that is not there,
                # fails the run rather than letting it look complete.
                ran = report["passed"] + report["skipped"]
                data["unmatched"] = [n for n in selection["selectors"]
                                     if not any(c == n or c.startswith(n + ".") for c in ran)]
                if data["unmatched"]:
                    print("Selected names ran no test: " + ", ".join(data["unmatched"]), file=sys.stderr, flush=True)
                    rc = data["exit_code"] = 1
            data.update(cases_sha256=hashlib.sha256(content).hexdigest(),
                        tests_sha256=hashlib.sha256((evidence / "tests.log").read_bytes()).hexdigest(),
                        passed=len(report["passed"]), skipped=len(report["skipped"]),
                        complete=rc == 0 and not report["skipped"])
        (evidence / "run.json").write_text(json.dumps(data, indent=2))
        return rc


if __name__ == "__main__":
    sys.exit(main())
