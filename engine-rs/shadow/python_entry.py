"""Run engine/controller.py with a fixed clock and seeded IDs, for comparison with Rust only.

The shipped engine never reads these settings: this entry point patches core.now and core.uid in
this process before the controller and its handlers import them, then runs the unmodified
controller as __main__. Usage: python3 -I -B python_entry.py ENGINE_DIR [controller args]
Reads MW_SHADOW_CLOCK (seconds) and MW_SHADOW_SEED from the environment.
"""
import hashlib
import os
import runpy
import sys

engine = os.path.abspath(sys.argv.pop(1))
sys.path.insert(0, engine)
import core  # noqa: E402

clock = int(os.environ["MW_SHADOW_CLOCK"])
seed = os.environ["MW_SHADOW_SEED"]
count = [0]


def now():
    return clock


def uid():
    count[0] += 1
    return hashlib.sha256(f"{seed}/{count[0]}".encode()).hexdigest()[:32]


core.now, core.uid = now, uid
sys.argv[0] = os.path.join(engine, "controller.py")
runpy.run_path(sys.argv[0], run_name="__main__")
