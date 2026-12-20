"""Freeze a controller export without holding its scheduler behind bulk file I/O."""
import os
from pathlib import Path
import shutil
import stat

from core import require


def inventory(home, roots):
    """Compare file generations across snapshot capture, including membership changes."""
    entries = {}

    def visit(path):
        info = path.lstat()
        entries[path] = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(path) as children:
                for child in children:
                    visit(Path(child.path))

    for name in roots:
        path = home / name
        if path.exists():
            visit(path)
    return entries


def expand(directory, meta):
    """Materialize independent workspace copies. Never extract links or accept a path outside the drafts."""
    if meta["schema"] == 1:
        require("copies" not in meta, "INVALID_BACKUP")
        return
    require(meta["schema"] == 2 and isinstance(meta.get("copies"), dict), "INCOMPATIBLE")

    def workspace(name):
        path = Path(name)
        require(len(path.parts) >= 4 and path.parts[0] == "workspaces" and path.parts[1] in meta["workspaces"]
                and ".." not in path.parts and ".git" not in path.parts and str(path) == name, "INVALID_BACKUP")
        return directory / path

    for dest, source in meta["copies"].items():
        src, dst = workspace(source), workspace(dest)
        require(source not in meta["copies"] and src.is_file() and not dst.exists(), "INVALID_BACKUP")
        dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with src.open("rb") as data, dst.open("xb") as out:
            shutil.copyfileobj(data, out)
        dst.chmod(0o700 if src.stat().st_mode & 0o100 else 0o600)
