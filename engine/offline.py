"""Trusted deterministic transformation tool. No source programs or hooks executed."""

import json
import subprocess
import sys
from pathlib import Path

spec = json.loads(sys.stdin.buffer.read())  # UTF-8, whatever the locale
for repo, patch in spec["patches"].items():
    if patch:
        r = subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "apply",
                "--whitespace=error",
                "-",
            ],
            cwd=Path(repo),
            input=patch.encode(),
            capture_output=True,
        )
        if r.returncode:
            sys.exit(3)
print(json.dumps(dict(outcome="edited", usage=dict(input=0, output=0, cash=0), model="patch")))
