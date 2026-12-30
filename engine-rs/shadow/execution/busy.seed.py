"""A running proof keeps execution.configure from applying (engine-rs/shadow/execution/busy.jsonl)."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("proof", "p-running", dict(project="demo", state="running"))
c.unlock()
c.close()
