"""Non-UTF-8 Git names (#257) for engine-rs/shadow/knowledge/opaque.jsonl: see ../opaque.py."""
import os
import runpy
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "engine"))
shared = runpy.run_path(str(root / "engine-rs/shadow/opaque.py"), init_globals={"MODULE": "knowledge"})
