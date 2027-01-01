"""A linked kind directory inside the curated repository: `ontology.rebuild` refuses it."""
import os
import runpy
import sys
from pathlib import Path

runpy.run_path(str(Path(__file__).with_name("seed.py")), run_name="__main__")
from core import Context  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
intelligence = home / "intelligence"
c = Context(home, "seed")
c.put("claim", "oc1", dict(project="other", rule="r", scope=["y"], source="s", confidence="c"))
c.unlock()
c.close()
(intelligence / "other").mkdir()
(intelligence / "other" / "claim").symlink_to(home / "fixture")
