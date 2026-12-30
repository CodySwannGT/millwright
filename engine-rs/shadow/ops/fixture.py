"""Shared synthetic state for engine-rs/shadow/ops/*.seed.py. Files the requests name live under
FILES, outside both twin homes, and are only read by the operations under test (except the
platform prefix, which release.py creates once and then reads)."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

FILES = Path("/tmp/mw-shadow-ops")
NOW = 1767000000


def private_file(name, text, mode=0o600):
    FILES.mkdir(mode=0o700, exist_ok=True)
    path = FILES / name
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)
    os.chmod(path, mode)
    return path


def context():
    c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
    c.instance = c.need("system", "instance")["uuid"]
    return c
