"""The state of engine-rs/shadow/delivery/flow.jsonl for request.jsonl: the cached `check.run`
answers from the stored proof, `git.prepare` refuses the pinned release after its guard, and a
second `release.request` submits a ticket through the same approved archive.
"""
import runpy
from pathlib import Path

here = Path(__file__).resolve().parent
seed = here / "flow.seed.py"
runpy.run_path(str(seed), run_name="__main__")
