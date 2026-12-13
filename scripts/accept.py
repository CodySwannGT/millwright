#!/usr/bin/env python3
"""Install an immutable feed in a new prefix and exercise only its public commands."""

import argparse
import hashlib
import json
import os
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODES = {
    "accept": ["discover", "-s", "tests", "-v"],
    "recovery": [
        "-v",
        "test_ops",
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


def main():
    arg = argparse.ArgumentParser()
    arg.add_argument("mode", choices=MODES)
    arg.add_argument("--feed", type=Path, default=ROOT / "dist")
    arg.add_argument("--evidence", type=Path)
    arg.add_argument("--prefix", type=Path)
    a = arg.parse_args()
    os.umask(0o077)
    start = time.monotonic()
    feed = a.feed.resolve()
    evidence = (a.evidence or ROOT / "target" / (a.mode + "-" + str(time.time_ns()))).resolve()
    evidence.mkdir(parents=True, exist_ok=False)
    meta = json.loads((feed / "stable.json").read_text())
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
        package = (prefix / "current").resolve()
        exe = package / "bin/millwright"
        env = {
            k: os.environ[k]
            for k in ("HOME", "PATH", "TMPDIR", "LANG", "PLAYWRIGHT_BROWSERS_PATH", "DOCKER_CONTEXT", "USER")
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
        cmd = [sys.executable, "-B", "-m", "unittest", *MODES[a.mode]]
        with (evidence / "tests.log").open("w") as log:
            proc = subprocess.Popen(
                cmd, cwd=package, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
            )
            for line in proc.stdout:
                print(line, end="", flush=True)
                log.write(line)
                log.flush()
            rc = proc.wait()
        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        data = dict(
            package=meta,
            mode=a.mode,
            command=cmd,
            host=os.uname().sysname,
            arch=os.uname().machine,
            start=int(time.time() - (time.monotonic() - start)),
            elapsed=time.monotonic() - start,
            child_cpu=usage.ru_utime + usage.ru_stime,
            maxrss=usage.ru_maxrss,
            exit_code=rc,
            trace_sha256=hashlib.sha256((evidence / "trace.jsonl").read_bytes()).hexdigest(),
        )
        (evidence / "run.json").write_text(json.dumps(data, indent=2))
        return rc


if __name__ == "__main__":
    sys.exit(main())
