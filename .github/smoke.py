"""Run the installed smoke suite in bounded, isolated module processes on one runner."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time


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


def run(selectors, env):
    started = time.monotonic()
    proc = subprocess.run([sys.executable, "-B", "-m", "unittest", "-v", *selectors],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    return proc, time.monotonic() - started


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
    failed, total, skipped = [], 0, 0
    with environment(prime) as env, ThreadPoolExecutor(max_workers=min(3, os.cpu_count() or 1)) as pool:
        jobs = {pool.submit(run, group, env): module for module, group in modules.items()}
        for job in as_completed(jobs):
            proc, elapsed = job.result()
            module = jobs[job]
            print(f"::group::{module} ({elapsed:.1f}s)", flush=True)
            sys.stdout.buffer.write(proc.stdout)
            print("\n::endgroup::", flush=True)
            count = re.search(rb"^Ran (\d+) tests? in ", proc.stdout, re.MULTILINE)
            if not count or int(count[1]) == 0 or proc.returncode:
                failed.append(module)
            if count:
                total += int(count[1])
            omissions = re.search(rb"^OK \(.*?skipped=(\d+)", proc.stdout, re.MULTILINE)
            if omissions:
                skipped += int(omissions[1])
    print(f"Ran {total} installed tests across {len(modules)} modules")
    print(f"Skipped {skipped} of {total} selected tests")
    after = os.times()
    cpu = sum(after[:4]) - sum(before[:4])
    print(f"Smoke CPU including setup: {cpu:.2f}s")
    if failed:
        raise SystemExit("Failed or empty modules: " + ", ".join(failed))


if __name__ == "__main__":
    main(sys.argv[1:])
