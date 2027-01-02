"""Run the installed smoke suite in bounded, isolated module processes on one runner.

MW_SMOKE_PART=2/3 runs the second of three parts of the given tests. MW_SMOKE_REPORT names a file for what ran.
smoke_parts.py then checks that the parts together ran every test once, all on the same package.

An entry may name a whole module beside single tests of it. The module then runs once.

MW_SMOKE_TIMES names a file with the seconds that each module took before. With it the parts take equally long. Wrong or
missing times only make them uneven. MW_SMOKE_EXTRA is how many seconds of other work the first part has.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time

JOBS = 3  # Modules at the same time.


@contextmanager
def environment(prime):
    if not prime:
        yield os.environ
        return
    # The installed CLI runs python3 -I -B. It ignores PYTHONPYCACHEPREFIX and
    # cannot create caches itself. Keep every byte outside the verified install.
    binary = Path(os.environ["MW_BIN"]).resolve(strict=True)
    controller = binary.parents[1] / "engine/controller.py"
    with tempfile.TemporaryDirectory(prefix="mw-smoke-") as tmp:
        root = Path(tmp).resolve()
        command = [sys.executable, "-X", f"pycache_prefix={root / 'cache'}"]
        subprocess.run([*command, "-IB", "-m", "compileall", "-q", "--invalidation-mode", "checked-hash",
                        controller.parent], check=True)
        # Populate standard library imports in that same private prefix once.
        reply = subprocess.check_output([*command, "-I", controller],
                                        input=b'{"schema":1,"op":"help","args":{}}')
        if not json.loads(reply)["ok"]:
            raise SystemExit("Installed controller failed to load")
        # Only this exact CLI invocation gets the prefix. Leave other interpreters alone.
        shim = root / "python3"
        shim.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = -I ] && [ "$2" = -B ] && [ "$3" = ' + shlex.quote(str(controller)) + ' ]; then\n'
            '  printf . >> ' + shlex.quote(str(root / "uses")) + '\n'
            '  exec ' + shlex.join(command) + ' "$@"\n'
            'fi\nexec ' + shlex.quote(sys.executable) + ' "$@"\n'
        )
        shim.chmod(0o700)
        yield dict(os.environ, MW_BIN=str(binary), PATH=str(root) + os.pathsep + os.environ["PATH"])
        uses = root / "uses"
        print(f"Controller launches with private cache: {uses.stat().st_size if uses.exists() else 0}")


def completed(report, selectors):
    """The installed runner accounts for discovered cases. Also reject an empty dotted selector."""
    try:
        data = json.loads(report.read_bytes())
    except (OSError, ValueError):
        return set()
    if not isinstance(data, dict) or data.get("skipped") != []:
        return set()
    passed = data.get("passed")
    if not isinstance(passed, list) or not all(isinstance(name, str) and name for name in passed):
        return set()
    covered = set()
    for selector in selectors:
        matches = {name for name in passed if name == selector or name.startswith(selector + ".")}
        if not matches or matches & covered:
            return set()
        covered.update(matches)
    return covered if len(covered) == len(passed) else set()


def installed():
    """The sha256 of the package that is tested, when this runs in an installation."""
    here = Path.cwd().resolve()
    try:
        healthy = json.loads((here.parents[1] / "install.json").read_bytes())["healthy"]
    except (OSError, IndexError, ValueError, KeyError):
        return None
    return healthy if here.parent.name == "versions" and here.name == healthy else None


def run(selectors, env):
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="mw-smoke-cases-") as tmp:
        report = Path(tmp) / "cases.json"
        # This process pool already owns parallelism. Keep one runner per module.
        proc = subprocess.run([sys.executable, "-B", "scripts/accept_suite.py", report, "complete", "-v", *selectors],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=dict(env, MW_ACCEPT_JOBS="1"))
        cases = completed(report, selectors) if proc.returncode == 0 else set()
    return proc, time.monotonic() - started, cases


def once(module, group):
    """Only the module, if it is listed beside single tests of it. An entry that is there twice stays, and the run fails."""
    return [module] if module in group and len(set(group)) == len(group) else group


def share(modules, part, parts, times, extra=0):
    """The modules of one part, the slowest first. Every part works this out for itself and has to get the same answer."""
    usual = sum(times.values()) / len(times) if times else 1
    cost = {module: times.get(module, usual) for module in modules}
    load, mine = [extra * JOBS, *[0] * (parts - 1)], []
    for module in sorted(modules, key=lambda module: -cost[module]):
        least = load.index(min(load))
        load[least] += cost[module]
        if least == part - 1:
            mine.append(module)
    return {module: modules[module] for module in mine}


def main(selectors):
    before = os.times()
    prime = selectors[:1] == ["--cache"]
    if prime:
        selectors = selectors[1:]
    if not selectors:
        raise SystemExit("No smoke tests selected")
    # Keep class and module fixtures together, including non-adjacent method selectors.
    modules = {}
    for selector in selectors:
        modules.setdefault(selector.partition(".")[0], []).append(selector)
    part, parts = map(int, os.environ.get("MW_SMOKE_PART", "1/1").split("/"))
    if not 1 <= part <= parts <= len(modules):
        raise SystemExit(f"There is no part {part} of {parts} for {len(modules)} modules")
    times = os.environ.get("MW_SMOKE_TIMES")
    times = json.loads(Path(times).read_text()) if times else {}
    modules = share(modules, part, parts, times, float(os.environ.get("MW_SMOKE_EXTRA", 0)))
    chosen = [selector for group in modules.values() for selector in group]
    print(f"Part {part} of {parts}: {len(chosen)} of {len(selectors)} entries in the list", flush=True)
    failed, ran, seconds = [], [], {}
    with environment(prime) as env, ThreadPoolExecutor(max_workers=min(JOBS, os.cpu_count() or 1)) as pool:
        jobs = {pool.submit(run, once(module, group), env): module for module, group in modules.items()}
        for job in as_completed(jobs):
            proc, elapsed, cases = job.result()
            module = jobs[job]
            seconds[module] = round(elapsed, 1)
            print(f"::group::{module} ({elapsed:.1f}s)", flush=True)
            sys.stdout.buffer.write(proc.stdout)
            print("\n::endgroup::", flush=True)
            if not cases:
                failed.append(module)
            ran += cases
    after = os.times()
    cpu = sum(after[:4]) - sum(before[:4])
    print(f"Smoke CPU including setup: {cpu:.2f}s")
    if failed:
        raise SystemExit("Failed or incomplete modules: " + ", ".join(failed))
    print(f"Ran {len(ran)} installed tests across {len(modules)} modules")
    print(f"Skipped 0 of {len(ran)} selected tests")
    if report := os.environ.get("MW_SMOKE_REPORT"):
        Path(report).write_text(json.dumps(dict(part=part, parts=parts, listed=selectors, chosen=chosen, ran=sorted(ran),
                                                seconds=seconds, package=installed())))


if __name__ == "__main__":
    main(sys.argv[1:])
