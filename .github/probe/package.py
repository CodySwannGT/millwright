#!/usr/bin/env python3
"""Unsigned packaging step: the archive half of scripts/release.py build().

It takes the file list from the source tree's own release.inputs() and writes
the tarball with the same tar/gzip settings. It reads no key, writes no
manifest and signs nothing. Usage: package.py SOURCE_TREE OUT.tar.gz
"""
import gzip
import importlib.util
import io
import sys
import tarfile
from pathlib import Path

src = Path(sys.argv[1]).resolve()
spec = importlib.util.spec_from_file_location("release_under_test", src / "scripts/release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
assert release.ROOT == src, (release.ROOT, src)
with (
    open(sys.argv[2], "wb") as f,
    gzip.GzipFile(fileobj=f, mode="wb", filename="", mtime=0, compresslevel=9) as z,
    tarfile.open(fileobj=z, mode="w|") as tf,
):
    for p, name in release.inputs():
        data = p.read_bytes()
        entry = tarfile.TarInfo(name)
        entry.mode = 0o755 if p.stat().st_mode & 0o111 else 0o644
        entry.size = len(data)
        tf.addfile(entry, io.BytesIO(data))
