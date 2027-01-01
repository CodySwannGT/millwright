"""Private bridge for independent reviewers. No network, provider access or automatic signing.

This now runs `millwright review prompt|attest|history|score` from the same release. It stays until
one published release after the Python engine is removed (#234), then goes with a changelog note.
"""
import os
from pathlib import Path
import sys

USAGE = "usage: millwright review [-h] {prompt,attest,history,score} ...\n"
args = sys.argv[1:]
if args[:1] in (["-h"], ["--help"]):
    sys.stdout.write(USAGE + "\n" + __doc__.splitlines()[0] + "\n")
    sys.exit(0)
if not args or args[0] not in ("prompt", "attest", "history", "score"):
    sys.stderr.write(USAGE + "millwright review: error: choose prompt, attest, history or score\n")
    sys.exit(2)
root = Path(__file__).resolve().parents[1]
exe = root / "bin" / "millwright"
if not exe.is_file():
    exe = root / "target" / "release" / "millwright"
try:
    os.execv(exe, [str(exe), "review", *args])
except OSError:
    sys.exit("millwright review is unavailable: build or install this release's binary")
