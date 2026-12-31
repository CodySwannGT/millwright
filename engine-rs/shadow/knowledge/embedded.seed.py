"""The mirrors, projects and proposals of engine-rs/shadow/readiness/embedded.seed.py."""
import runpy
from pathlib import Path

runpy.run_path(str(Path(__file__).resolve().parents[1] / "readiness" / "embedded.seed.py"), run_name="__main__")
