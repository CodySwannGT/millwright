"""The mirrors and projects of embedded.seed.py without its scans: refresh.jsonl proposes the
embedded refresh tickets itself, through `work.submit`."""
import runpy
from pathlib import Path

runpy.run_path(str(Path(__file__).resolve().parent / "embedded.seed.py"), init_globals={"SCAN": False},
               run_name="__main__")
