"""Run the installed smoke suite in bounded, isolated module processes on one runner."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import re
import subprocess
import sys
import time


def run(selectors):
    started = time.monotonic()
    proc = subprocess.run([sys.executable, "-B", "-m", "unittest", "-v", *selectors],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return proc, time.monotonic() - started


def main(selectors):
    if not selectors:
        raise SystemExit("No smoke tests selected")
    # Keep class and module fixtures together, including non-adjacent method selectors.
    modules = {}
    for selector in selectors:
        modules.setdefault(selector.partition(".")[0], []).append(selector)
    failed, total = [], 0
    with ThreadPoolExecutor(max_workers=min(3, os.cpu_count() or 1)) as pool:
        jobs = {pool.submit(run, group): module for module, group in modules.items()}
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
    print(f"Ran {total} installed tests across {len(modules)} modules")
    if failed:
        raise SystemExit("Failed or empty modules: " + ", ".join(failed))


if __name__ == "__main__":
    main(sys.argv[1:])
