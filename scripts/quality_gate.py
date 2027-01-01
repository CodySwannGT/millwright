#!/usr/bin/env python3
"""Check Millwright's committed source using the installed Python and JS parsers.

This now runs `millwright quality-gate` from the same release. It stays until one published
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
    os.execv(exe, [str(exe), "quality-gate", *sys.argv[1:]])
except OSError:
    sys.exit("millwright quality-gate is unavailable: build or install this release's binary")
