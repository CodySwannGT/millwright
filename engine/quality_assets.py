"""An owner-pinned boundary for archived inputs retained unchanged in Git."""

from pathlib import PurePosixPath
import re

from core import canonical, digest, require

# This is not a general ignore file. Scripts, configuration, declarations, docs,
# controls, executable files and hidden paths cannot be removed from checks.
ARCHIVES = {".jsonl", ".ndjson", ".parquet", ".mp4", ".webm", ".mov", ".mp3", ".wav", ".flac"}


def validate(manifest, aliases):
    require(isinstance(manifest, dict) and manifest and set(manifest) <= set(aliases)
            and len(canonical(manifest)) <= 512 * 1024, "invalid_asset_manifest")
    for files in manifest.values():
        require(isinstance(files, dict) and files, "invalid_asset_manifest")
        for path, oid in files.items():
            require(isinstance(path, str) and path.isprintable() and "\\" not in path
                    and all(part and not part.startswith(".") for part in path.split("/"))
                    and PurePosixPath(path).suffix.lower() in ARCHIVES
                    and isinstance(oid, str) and re.fullmatch("[a-f0-9]{40}(?:[a-f0-9]{24})?", oid),
                    "invalid_asset_manifest")


def summary(manifest):
    return {repo: dict(files=len(files), sha256=digest(files)) for repo, files in manifest.items()}


def pinned(mode, kind, oid, expected):
    require(mode == b"100644" and kind == b"blob" and oid.decode() == expected, "preserved_asset_changed")


def verify(path, ref, files, git):
    """Reject drift before advancing a mirror, without reading any asset bodies."""
    if not files:
        return
    missing = set(files)
    for row in git(path, "ls-tree", "-rz", ref, binary=True).split(b"\0")[:-1]:
        meta, name = row.split(b"\t", 1)
        key = name.decode()
        if key in missing:
            pinned(*meta.split(), files[key])
            missing.remove(key)
    require(not missing, "preserved_asset_changed")
