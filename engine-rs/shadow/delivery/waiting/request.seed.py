"""Waiting for `work.current` and `work.submit` in Rust (`work.rs` still hands
`ticket_refinement.plan` and `ticket_refinement.validate` to Python). The state of
engine-rs/shadow/delivery/flow.jsonl: the cached `check.run` answers from the stored proof,
`git.prepare` refuses the pinned release after its guard, and a second `release.request` submits a
ticket through the same approved archive.
"""
import runpy
from pathlib import Path

here = Path(__file__).resolve().parent
seed = next(p for p in (here / "flow.seed.py", here.parent / "flow.seed.py") if p.exists())
runpy.run_path(str(seed), run_name="__main__")
