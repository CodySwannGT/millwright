"""A linked curated directory: `ontology.rebuild` refuses it, as it refuses a linked page."""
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
shutil.move(str(intelligence), str(home / "elsewhere"))
intelligence.symlink_to(home / "elsewhere")
