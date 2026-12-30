"""Curated pages lost from a surviving repository: `ontology.rebuild` restores this project's only."""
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
c = Context(home, "seed")
for tid in ("alpha", "beta"):
    knowledge.handle(c, "ontology.put", dict(project="demo", id=tid, meaning=f"Term {tid}", scope=["x"],
                                             source="seed"))
knowledge.handle(c, "ontology.put", dict(project="other", id="gamma", meaning="Other", scope=["y"], source="s"))
c.unlock()
c.close()
for page in ("demo/term/alpha.md", "demo/claim/seed-c2.md", "demo/project/demo.md", "other/term/gamma.md"):
    (intelligence / page).unlink()
