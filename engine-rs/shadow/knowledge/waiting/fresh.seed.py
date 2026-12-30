"""A complete loss of the curated repository: `ontology.rebuild` replays every project's history."""
import os
import runpy
import shutil
import sys
from pathlib import Path

runpy.run_path(str(Path(__file__).parent.parent / "seed.py"), run_name="__main__")
from core import Context  # noqa: E402
import knowledge  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
intelligence = home / "intelligence"
shutil.rmtree(intelligence)
