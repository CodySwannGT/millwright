"""Run the tests of every Rust package here, with the test programs side by side. `cargo test` runs them one after another,
and most of them use a single core.

The main package is built alone, as a release builds it. All other packages, if there are any, are built together.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

# Programs at the same time. Two for each core were the fastest on GitHub's computers, where 4, 6, 8 and 30 were tried.
JOBS = int(os.environ.get("MW_RUST_JOBS") or 2 * (os.cpu_count() or 1))


def cargo(*args):
    done = subprocess.run(["cargo", *args], stdout=subprocess.PIPE)
    if done.returncode:
        raise SystemExit(f"Rust tests: cargo {args[0]} failed")
    return done.stdout


def groups():
    found = json.loads(cargo("metadata", "--locked", "--no-deps", "--format-version", "1"))
    main = Path(found["workspace_root"]) / "Cargo.toml"
    alone = [p for p in found["packages"] if Path(p["manifest_path"]) == main]
    return [group for group in (alone, [p for p in found["packages"] if p not in alone]) if group]


def programs(packages):
    """The name, folder and command of each test program, after building them all."""
    options = [word for p in packages for word in ("-p", p["name"])]
    built = cargo("test", "--locked", "--no-run", "--message-format=json-render-diagnostics", *options)
    for row in map(json.loads, built.splitlines()):
        if row["reason"] == "compiler-artifact" and row["profile"]["test"] and row["executable"]:
            folder = Path(row["manifest_path"]).parent
            yield f"{folder.name}: {row['target']['name']} ({row['target']['kind'][0]})", folder, [row["executable"]]
    if any("lib" in kind for p in packages for target in p["targets"] for kind in target["kind"]):
        # With the same packages as above. With fewer of them cargo would build everything once more.
        yield "examples in the documentation", Path.cwd(), ["cargo", "test", "--locked", "--doc", *options]


def run(folder, command):
    """As `cargo test` starts it: in the folder of its package."""
    started = time.monotonic()
    done = subprocess.run(command, cwd=folder, env=dict(os.environ, CARGO_MANIFEST_DIR=str(folder)),
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    counts = [int(n) for n in re.findall(rb"^test result: ok\. (\d+) passed; 0 failed;", done.stdout, re.M)]
    return done, counts, time.monotonic() - started


def main():
    started = time.monotonic()
    found = [program for group in groups() for program in programs(group)]
    print(f"Built {len(found)} test programs in {time.monotonic() - started:.0f} s. Running up to {JOBS} at a time.", flush=True)
    started, failed, total = time.monotonic(), [], 0
    with ThreadPoolExecutor(JOBS) as pool:
        jobs = {pool.submit(run, folder, command): name for name, folder, command in found}
        for job in as_completed(jobs):
            done, counts, seconds = job.result()
            good = done.returncode == 0 and counts
            print(f"::group::{'' if good else 'FAILED '}{jobs[job]} ({sum(counts)} tests, {seconds:.1f} s)", flush=True)
            sys.stdout.buffer.write(done.stdout)
            print("\n::endgroup::", flush=True)
            total += sum(counts)
            if not good:
                failed.append(jobs[job])
    if failed:
        raise SystemExit("Rust tests: failed, or ended without a result: " + "; ".join(sorted(failed)))
    if not total:
        raise SystemExit("Rust tests: there were none")
    print(f"Ran {total} Rust tests of {len(found)} programs in {time.monotonic() - started:.0f} s")


if __name__ == "__main__":
    main()
