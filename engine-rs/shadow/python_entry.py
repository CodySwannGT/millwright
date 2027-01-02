"""Run engine/controller.py with a fixed clock and seeded IDs, for comparison with Rust only.

The shipped engine never reads these settings: this entry point patches core.now, core.uid and
time.process_time in this process before the controller and its handlers import them, then runs
the unmodified controller as __main__. Usage: python3 -I -B python_entry.py ENGINE_DIR [--script FILE ARGS | -c CODE]
Reads MW_SHADOW_CLOCK (seconds) and MW_SHADOW_SEED from the environment.
"""
import hashlib
import os
import runpy
import subprocess
import sys
import time
import types

engine = os.path.abspath(sys.argv.pop(1))
sys.path.insert(0, engine)
import core  # noqa: E402

seed = os.environ["MW_SHADOW_SEED"]
count = [0]


def now():
    # Read on each call, so a seed script may move the clock between steps.
    return int(os.environ["MW_SHADOW_CLOCK"])


def uid():
    count[0] += 1
    return hashlib.sha256(f"{seed}/{count[0]}".encode()).hexdigest()[:32]


core.now, core.uid = now, uid
# CPU time is never reproducible (metric_store's page budget and progress report): both sides read
# 0.0 in comparisons, as mw_store::process_time does in shadow builds.
time.process_time = lambda: 0.0
# The monotonic clock is never reproducible either (economy's started_ns): both sides read the
# comparison second in nanoseconds, as mw_store::monotonic_ns does in shadow builds.
time.monotonic_ns = lambda: int(os.environ["MW_SHADOW_CLOCK"]) * 10**9


def _pinned(module, **values):
    """A copy of `module` with some attributes pinned, for one engine module only."""
    copy = types.ModuleType(module.__name__)
    copy.__dict__.update(module.__dict__)
    copy.__dict__.update(values)
    return copy


import cut_off  # noqa: E402
import delivery  # noqa: E402
import delivery_checks  # noqa: E402
import metric_events  # noqa: E402
import outside  # noqa: E402
import secrets  # noqa: E402
import second_look  # noqa: E402
import work  # noqa: E402

# Idle processor time is never reproducible either: both sides read the comparison second, as
# mw_engine's metric_events::idle_seconds does in shadow builds.
metric_events.idle_seconds = lambda: float(os.environ["MW_SHADOW_CLOCK"])

# A lease's driver is the serving process (mw_store::driver_pid in shadow builds, which cut_off
# compares with it too), and delivery's elapsed times are never reproducible (its monotonic() in
# shadow builds): pinned for those modules only, since other code waits on the real clocks.
work.os = _pinned(os, getpid=lambda: 4194302)
cut_off.os = _pinned(os, getpid=lambda: 4194302)
# A second look is for the process that waits for it (the lease's driver above).
second_look.os = _pinned(os, getpid=lambda: 4194302)
delivery.time = _pinned(time, monotonic=lambda: 0.0)
# A test's run times itself in delivery_checks (test_command's elapsed, which check.baseline
# reports), and its budget deadline comes from delivery's clock above: both read the same one.
delivery_checks.time = _pinned(time, monotonic=lambda: 0.0)
# A place's key is never reproducible either: both sides draw it from two seeded IDs, as
# mw_store::key_hex32 does in shadow builds, so both twins hold the same key.
outside.secrets = _pinned(secrets, token_hex=lambda n=32: uid() + uid() if n == 32 else secrets.token_hex(n))
# Git commit dates follow the same clock (mw_store::shadow_clock on the Rust side), so both twins
# write identical commits: only for `git` commands run with an explicit environment.
_run = subprocess.run


def _run_with_git_dates(args, *rest, **kw):
    env = kw.get("env")
    if env is not None and isinstance(args, (list, tuple)) and args and args[0] == "git":
        stamp = f"@{os.environ['MW_SHADOW_CLOCK']} +0000"
        kw["env"] = dict(env, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
    return _run(args, *rest, **kw)


subprocess.run = _run_with_git_dates
if sys.argv[1:2] == ["-c"]:
    # Inline code, as python3 -c, with the same clock and IDs: python_entry.py ENGINE -c CODE
    code = sys.argv[2]
    sys.argv = ["-c"] + sys.argv[3:]
    exec(compile(code, "<string>", "exec"), {"__name__": "__main__"})
    sys.exit(0)
if sys.argv[1:2] == ["--script"]:
    # A fixture seed script, run with the same clock and IDs: python_entry.py ENGINE --script FILE ARGS
    sys.argv = sys.argv[2:]
else:
    sys.argv[0] = os.path.join(engine, "controller.py")
runpy.run_path(sys.argv[0], run_name="__main__")
