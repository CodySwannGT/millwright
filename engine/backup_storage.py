"""A per-export, owner-pinned volume for the anonymous frozen tar."""
import contextlib
import os
from pathlib import Path
import stat

from core import Error, require


class Material:
    """Charge the copied database, unique drafts and metadata before writing them."""

    def __init__(self, root, plan):
        require(isinstance(plan, dict) and set(plan) == {"limit", "reserve"}
                and all(type(n) is int and 0 < n < 2**63 for n in plan.values()), "INVALID_MATERIAL")
        self.root, self.plan = root, plan
        fs = os.statvfs(root)
        self.block = fs.f_frsize
        require(self.block > 0, "MATERIAL_CAPACITY")
        self.used = self.block
        self.parents = {root}
        self.check(plan["limit"])

    def charge(self, path, size):
        parent = path.parent
        require(parent.is_relative_to(self.root), "INVALID_MATERIAL")
        while parent not in self.parents:
            self.parents.add(parent)
            self.used += self.block
            parent = parent.parent
        self.used += ((size + self.block - 1) // self.block) * self.block
        require(self.used <= self.plan["limit"], "MATERIAL_LIMIT")

    def check(self, extra=0):
        fs = os.statvfs(self.root)
        require(fs.f_bavail * fs.f_frsize >= self.plan["reserve"] + extra, "MATERIAL_CAPACITY")


def expansion(members, copies, block, limit):
    """Budget the restored files before publishing either encrypted stream."""
    require(type(limit) is int and 0 < limit < 2**63 and block > 0, "INVALID_EXPANSION")
    sizes = dict.fromkeys(copies.values())
    parents = set()
    used = 0

    def charge(name, size):
        nonlocal used
        parent = Path(name).parent
        while parent not in parents:
            parents.add(parent)
            used += block
            parent = parent.parent
        used += ((size + block - 1) // block) * block
        require(used <= limit, "EXPANSION_LIMIT")

    for entry in members:
        require(entry.isfile() and entry.name not in copies, "INCOMPLETE_SNAPSHOT")
        charge(entry.name, entry.size)
        if entry.name in sizes:
            require(sizes[entry.name] is None, "INCOMPLETE_SNAPSHOT")
            sizes[entry.name] = entry.size
    for name, source in copies.items():
        require(sizes[source] is not None, "INCOMPLETE_SNAPSHOT")
        charge(name, sizes[source])
    require(used > 0, "INCOMPLETE_SNAPSHOT")
    return used


def check_plan(home, plan):
    require(isinstance(plan, dict) and set(plan) == {"directory", "device", "inode", "limit", "reserve"}
            and isinstance(plan["directory"], str) and "\x00" not in plan["directory"]
            and all(type(plan[k]) is int and 0 < plan[k] < 2**63 for k in ("device", "inode", "limit", "reserve")),
            "INVALID_SCRATCH")
    path = Path(plan["directory"])
    require(path.anchor == "/" and len(path.parts) > 1 and str(path) == plan["directory"]
            and ".." not in path.parts and not path.is_relative_to(home) and not home.is_relative_to(path)
            and plan["device"] != home.stat().st_dev, "INVALID_SCRATCH")
    return path


@contextlib.contextmanager
def directory(path, plan):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            previous, fd = fd, os.open(part, flags, dir_fd=fd)
            os.close(previous)
        entry = os.fstat(fd)
        require((entry.st_dev, entry.st_ino) == (plan["device"], plan["inode"])
                and entry.st_uid == os.geteuid() and stat.S_IMODE(entry.st_mode) == 0o700, "SCRATCH_CHANGED")
        yield fd
    finally:
        os.close(fd)


def space(fd, minimum):
    usage = os.fstatvfs(fd)
    require(usage.f_bavail * usage.f_frsize >= minimum, "SCRATCH_CAPACITY")


def anonymous(directory_fd):
    require(hasattr(os, "O_TMPFILE") and hasattr(os, "posix_fallocate"), "SCRATCH_UNAVAILABLE")
    fd = os.open(".", os.O_TMPFILE | os.O_EXCL | os.O_RDWR | os.O_CLOEXEC, 0o600, dir_fd=directory_fd)
    return os.fdopen(fd, "w+b")


class Snapshot:
    def __init__(self, stream, plan, path):
        self.stream, self.plan, self.path = stream, plan, path
        f = os.fstat(stream.fileno())
        require(stat.S_ISREG(f.st_mode) and f.st_dev == plan["device"] and f.st_uid == os.geteuid()
                and f.st_nlink == 0 and not f.st_mode & 0o077, "SCRATCH_CHANGED")

    def reserve(self):
        # Reserve space only after the controller releases its SQLite write transaction.
        try:
            os.posix_fallocate(self.stream.fileno(), 0, self.plan["limit"])
        except OSError:
            raise Error("SCRATCH_CAPACITY") from None
        space(self.stream.fileno(), self.plan["reserve"])

    def tell(self):
        return self.stream.tell()

    def write(self, data):
        require(self.tell() + len(data) <= self.plan["limit"], "SCRATCH_LIMIT")
        count = self.stream.write(data)
        require(count == len(data), "INCOMPLETE_SNAPSHOT")
        return count

    def drain(self, target):
        from backup_snapshot import drain_file
        size = self.tell()
        require(drain_file(self.finish(), target) == size, "INCOMPLETE_SNAPSHOT")

    def finish(self):
        size = self.tell()
        require(size > 0, "SCRATCH_EMPTY")
        self.stream.flush()
        require(os.fstat(self.stream.fileno()).st_size >= size, "INCOMPLETE_SNAPSHOT")
        self.stream.truncate(size)
        try:
            with directory(self.path, self.plan) as fd:
                space(fd, self.plan["reserve"])
        except OSError:
            raise Error("SCRATCH_CHANGED") from None
        return self.stream


@contextlib.contextmanager
def stage(home, plan):
    path = check_plan(home, plan)
    with contextlib.ExitStack() as stack:
        try:
            fd = stack.enter_context(directory(path, plan))
            space(fd, plan["reserve"] + plan["limit"])
            stream = stack.enter_context(anonymous(fd))
        except OSError:
            raise Error("SCRATCH_UNAVAILABLE") from None
        yield Snapshot(stream, plan, path)
