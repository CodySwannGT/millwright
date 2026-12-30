"""Prefixes for platform.jsonl: release.py creates and reads `prefix` (status only) and refuses the
world-writable `open-prefix`. No platform is installed, rolled back or provisioned."""
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fixture import FILES  # noqa: E402

FILES.mkdir(mode=0o700, exist_ok=True)
shutil.rmtree(FILES / "prefix", ignore_errors=True)
(FILES / "open-prefix").mkdir(exist_ok=True)
os.chmod(FILES / "open-prefix", 0o777)
