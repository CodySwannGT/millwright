"""Run engine/controller.py with a fixed clock and seeded IDs, for comparison with Rust only.

The shipped engine never reads these settings: this entry point patches core.now, core.uid and
time.process_time in this process before the controller and its handlers import them, then runs
the unmodified controller as __main__. Usage: python3 -I -B python_entry.py ENGINE_DIR [--script FILE ARGS | -c CODE]
Reads MW_SHADOW_CLOCK (seconds) and MW_SHADOW_SEED from the environment.
"""
import hashlib
import os
import runpy
import sys
import time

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
