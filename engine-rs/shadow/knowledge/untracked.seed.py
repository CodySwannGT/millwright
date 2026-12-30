"""Pages without their Git history: `ontology.rebuild` refuses to overwrite them."""
import os
import runpy
import shutil
import sys
from pathlib import Path

runpy.run_path(str(Path(__file__).with_name("seed.py")), run_name="__main__")
from core import Context  # noqa: E402
import knowledge  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
intelligence = home / "intelligence"
shutil.rmtree(intelligence / ".git")
