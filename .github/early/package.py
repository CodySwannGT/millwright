#!/usr/bin/env python3
"""Write the unsigned release archive for the early build lane.

This is only the archive half of ``scripts/release.py build``: the same file
list (``release.inputs()``) and the same tar and gzip settings. It reads no key,
writes no manifest and signs nothing, so its output cannot be installed. The
lane hashes the archive and deletes it.

Usage: package.py SOURCE_TREE OUT.tar.gz
"""

import gzip
import importlib.util
import io
import sys
import tarfile
from pathlib import Path


def main(source, out):
    src = Path(source).resolve()
    spec = importlib.util.spec_from_file_location("release_inputs", src / "scripts/release.py")
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    if release.ROOT != src:
        raise SystemExit(f"release.py resolved {release.ROOT}, expected {src}")
    with (
        open(out, "wb") as f,
        gzip.GzipFile(fileobj=f, mode="wb", filename="", mtime=0, compresslevel=9) as z,
        tarfile.open(fileobj=z, mode="w|") as tf,
    ):
        for p, name in release.inputs():
            data = p.read_bytes()
            entry = tarfile.TarInfo(name)
            entry.mode = 0o755 if p.stat().st_mode & 0o111 else 0o644
            entry.size = len(data)
            tf.addfile(entry, io.BytesIO(data))


if __name__ == "__main__":
    main(*sys.argv[1:3])
