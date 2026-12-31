"""Freeze a controller export without holding its scheduler behind bulk file I/O."""
# millwright-archive-6
import contextlib
import os
from pathlib import Path
import shutil
import stat
import tempfile

from core import require, safe


def drain_file(stream, target):
    """Count the actual transfer, including short reads and writes."""
    count = 0
    stream.seek(0)
    while data := stream.read(256 << 10):
        require(target.write(data) == len(data), "INCOMPLETE_SNAPSHOT")
        count += len(data)
    return count


class FrozenTar(contextlib.ExitStack):
    """Freeze before encryption. Release consumed space as output files grow."""

    part_size = 256 << 20
    max_parts = 16

    def __init__(self, home):
        super().__init__()
        self.home = home
        self.parts = []
        self.size = 0

    def tell(self):
        return self.size

    def write(self, data):
        # Bound descriptor use. Only the final part can grow past part_size.
        pending = memoryview(data)
        while pending:
            offset = self.size % self.part_size
            if not offset and len(self.parts) < self.max_parts:
                self.parts.append(self.enter_context(tempfile.TemporaryFile(dir=self.home)))
            chunk = pending if len(self.parts) == self.max_parts else pending[: self.part_size - offset]
            written = self.parts[-1].write(chunk)
            require(written == len(chunk), "INCOMPLETE_SNAPSHOT")
            self.size += written
            pending = pending[written:]
        return len(data)

    def drain(self, target):
        sent = 0
        for part in self.parts:
            sent += drain_file(part, target)
            part.close()
        require(sent == self.size, "INCOMPLETE_SNAPSHOT")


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
    require(type(meta["schema"]) is int, "INCOMPATIBLE")
    if meta["schema"] == 1:
        require("copies" not in meta, "INVALID_BACKUP")
        return
    require(meta["schema"] in (2, 3, 4, 5, 6) and isinstance(meta.get("copies"), dict), "INCOMPATIBLE")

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


def relocate_projects(c, directory, old_home, projects):
    """Rebind only generated references and exact, unedited project pages in the staged backup."""
    import knowledge

    old = Path(old_home)
    intel = directory / "intelligence"
    # A files-only snapshot loses an empty refs directory after Git packs all refs.
    # Restore that required directory without inventing heads or touching object data.
    for root in (intel / ".git", *(directory / "repos").glob("*/*.git")):
        if (root / "HEAD").is_file() and (root / "packed-refs").is_file() and (root / "objects").is_dir():
            (root / "refs").mkdir(mode=0o700, exist_ok=True)
    conflicts = []
    for before in projects:
        key = safe(before["id"])
        after = c.need("project", key)
        if before == after:
            continue
        dependencies = before.get("dependencies", {})
        sources = dependencies.get("sources") if isinstance(dependencies, dict) else None
        if (old != c.home and isinstance(sources, dict) and sources
                and sources.keys() == before["repos"].keys() == before["mirrors"].keys()):
            for name in sources:
                ref = old / "projects" / key / safe(name)
                rel = Path("repos") / key / (name + ".git")
                if before["repos"][name] != str(ref) or before["mirrors"][name] != str(old / rel):
                    continue  # Ordinary externally maintained adoption.
                mirror = directory / rel
                origins = knowledge.git(mirror, "config", "--local", "--null", "--get-all",
                                        "remote.origin.url", binary=True)
                require(origins == os.fsencode(ref) + b"\0", "REFERENCE_ORIGIN_CHANGED")
                require(after["repos"][name] == str(c.home / ref.relative_to(old)), "REFERENCE_PATH_CHANGED")
                knowledge.git(mirror, "config", "--local", "remote.origin.url", after["repos"][name])
        rel = f"{key}/project/{key}.md"
        page = intel / rel
        expected = knowledge.page_text("project", before).encode()
        if (not (intel / ".git").is_dir() or not page.is_file() or page.read_bytes() != expected
                or knowledge.git(intel, "status", "--porcelain", "--", rel)
                or knowledge.git(intel, "show", "HEAD:" + rel, binary=True) != expected
                or knowledge.git(intel, "show", ":" + rel, binary=True) != expected):
            conflicts.append(key)
            continue
        knowledge.curate(c, "project", after, root=intel)
    return conflicts
