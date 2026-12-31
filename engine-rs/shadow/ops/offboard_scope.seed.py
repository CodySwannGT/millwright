"""An operator file in the home and an active release, so offboard_scope.jsonl's retention plan
reaches the scope walk only after the release drains: the walk then finds the operator file.
Synthetic data only."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
(home / "notes.txt").write_text("operator notes")
c = Context(home, "seed")
c.put("release", "r-1", dict(project="demo", state="retired"))
c.unlock()
c.close()
