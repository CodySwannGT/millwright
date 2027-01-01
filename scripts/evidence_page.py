"""Sign one independently verified, bounded batch. No network or controller access.

This now runs `millwright metrics page` from the same release. It stays until one published
release after the Python engine is removed (#234), then goes with a changelog note.
"""
import os
from pathlib import Path
import sys

root = Path(__file__).resolve().parents[1]
exe = root / "bin" / "millwright"
if not exe.is_file():
    exe = root / "target" / "release" / "millwright"
try:
    os.execv(exe, [str(exe), "metrics", "page", *sys.argv[1:]])
except OSError:
    sys.exit("millwright metrics page is unavailable: build or install this release's binary")
