"""Read pinned blobs in bounded batches. Never send omitted inputs to a worker or verifier."""

import re

from core import Error, require
import delivery_checks as checks
import quality_assets


def limits(policy):
    def number(key, default, maximum):
        value = policy.get(key, default)
        require(type(value) is int and 1 <= value <= maximum, "invalid_resource_limit", key)
        return value

    memory = number("check_memory_mib", 512, 3072)
    require(memory >= 6, "invalid_resource_limit", "check_memory_mib")
    require(type(policy.get("check_scratch_exec", False)) is bool, "invalid_resource_limit", "check_scratch_exec")
    scratch = number("check_scratch_mib", 196, memory)
    return number("source_mib", 96, 512) << 20, memory, scratch


def exclusions(project):
    omitted = project.get("policy", {}).get("omit_private", {})
    require(isinstance(omitted, dict), "invalid_private_inputs")
    for path, oid in omitted.items():
        repo, _, rel = path.partition("/")
        require(repo in project["mirrors"] and rel and checks.PRIVATE.fullmatch(rel.rsplit("/", 1)[-1])
                and not set(rel.split("/")) & {"", ".", "..", ".git"}
                and isinstance(oid, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid),
                "invalid_private_inputs", path)
    return omitted


def path_text(raw):
    """Decode a byte path or NUL-delimited list without aliasing any Git name."""
    try:
        return raw.decode()
    except UnicodeDecodeError:
        raise Error("unsupported_path_encoding", "Git path is not UTF-8. See quality.inventory for skipped paths.") from None


def paths(root, pin, git):
    raw = git(root, "ls-tree", "--name-only", "-rz", pin, binary=True)
    return path_text(raw).split("\0")[:-1]


def spoken(project, pins):
    """The repositories that these revisions speak of. One that joined the project later is not among them."""
    later = project["mirrors"].keys() - pins.keys()
    require(later <= project.get("joined", {}).keys(), "missing_revision", ", ".join(sorted(later)))
    return {name: root for name, root in project["mirrors"].items() if name in pins}


def entries(project, pins, git):
    limit = limits(project.get("policy", {}))[0]
    there = spoken(project, pins)
    omitted = {path: oid for path, oid in exclusions(project).items() if path.partition("/")[0] in there}
    missing = set(omitted)
    assets = project.get("preserved_assets", {})
    total = count = 0
    for key, root in there.items():
        preserved = dict(assets.get(key, {}))
        for row in git(root, "ls-tree", "-rzl", pins[key], binary=True).split(b"\0")[:-1]:
            meta, path = row.split(b"\t", 1)
            mode, kind, oid, size = meta.split()
            path = path_text(path)
            if path in preserved:
                quality_assets.pinned(mode, kind, oid, preserved.pop(path))
                continue
            name = key + "/" + path
            require(mode in (b"100644", b"100755") and kind == b"blob", "unsupported_file", name)
            if name in omitted:
                require(oid.decode() == omitted[name], "private_input_changed", name)
                missing.remove(name)
                continue
            count += 1
            total += int(size)
            require(total < limit and count <= 20000, "source_budget")
            yield root, name, int(mode[-3:], 8), oid, int(size)
        require(not preserved, "preserved_asset_changed")
    require(not missing, "private_input_changed", min(missing, default=""))


def earlier(project, pins, git, paths):
    """These files as they were at earlier revisions, as far as they were there. Today's rules do not judge that source."""
    limit = limits(project.get("policy", {}))[0]
    rows = []
    for key, root in spoken(project, pins).items():
        for row in git(root, "ls-tree", "-rzl", pins[key], binary=True).split(b"\0")[:-1]:
            meta, path = row.split(b"\t", 1)
            mode, kind, oid, size = meta.split()
            name = key + "/" + path.decode(errors="replace")
            if name in paths and mode in (b"100644", b"100755") and int(size) < limit:
                rows.append((root, name, int(mode[-3:], 8), oid, int(size)))
    return read(rows, git)


def source(project, pins, git, *, include=None):
    return read((row for row in entries(project, pins, git) if include is None or row[1] in include), git)


def read(rows, git):
    files = {}

    def load(batch):
        buf = git(batch[0][0], "cat-file", "--batch", binary=True,
                  data=b"".join(row[3] + b"\n" for row in batch))
        start = 0
        for _, name, mode, oid, size in batch:
            header = oid + b" blob " + str(size).encode() + b"\n"
            require(buf.startswith(header, start), "invalid_source", name)
            start += len(header)
            end = start + size
            require(buf[end:end+1] == b"\n", "invalid_source", name)
            files[name] = mode, buf[start:end]
            start = end + 1
        require(start == len(buf), "invalid_source")

    batch, total = [], 0
    for row in rows:
        if batch and (batch[0][0] != row[0] or total + row[4] > 16 << 20):
            load(batch)
            batch, total = [], 0
        batch.append(row)
        total += row[4]
    if batch:
        load(batch)
    return files


def checkout(project, bases, branch, folders, git):
    omitted = exclusions(project)
    assets = project.get("preserved_assets", {})
    if omitted or assets:
        # Verify every omitted blob before creating any worktree.
        for _ in entries(project, bases, git):
            pass
    for key, folder in folders.items():
        hidden = [p.partition("/")[2] for p in omitted if p.startswith(key + "/")]
        hidden.extend(assets.get(key, {}))
        flags = ["--no-checkout"] if hidden else []
        git(project["mirrors"][key], "worktree", "add", *flags, "-b", branch, str(folder), bases[key])
        if hidden:
            git(folder, "read-tree", bases[key])
            git(folder, "update-index", "--skip-worktree", "-z", "--stdin",
                data=b"".join(p.encode() + b"\0" for p in hidden))
            git(folder, "checkout-index", "--all")
            require(not any((folder / path).exists() for path in hidden), "private_input_exposed")


def identities(root, pin, names, git):
    """Read literal entries from one tree, including mode and object type.

    A parent pathspec can hide or expand a child. Query each depth separately
    and bound argument bytes independently of the repository's total size.
    """
    result = dict.fromkeys(names)
    by_depth = {}
    for name in sorted(result):
        by_depth.setdefault(name.count("/"), []).append(name)

    def load(batch):
        paths = [":(literal)" + name for name in sorted(batch)]
        data = git(root, "ls-tree", "-z", pin, "--", *paths, binary=True)
        if not data:
            return
        require(data.endswith(b"\0"), "invalid_source")
        for row in data[:-1].split(b"\0"):
            entry, path = row.split(b"\t", 1)
            key = path_text(path)
            require(key in batch and result[key] is None, "invalid_source", key)
            result[key] = entry

    for group in by_depth.values():
        batch, size = set(), 0
        for name in group:
            cost = len(name.encode()) + 32
            if batch and size + cost > 48 << 10:
                load(batch)
                batch, size = set(), 0
            batch.add(name)
            size += cost
        load(batch)
    return result
