"""Read pinned blobs in bounded batches. Never send omitted inputs to a worker or verifier."""

import re

from core import require
import delivery_checks as checks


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


def entries(project, pins, git):
    limit = limits(project.get("policy", {}))[0]
    omitted = exclusions(project)
    missing = set(omitted)
    total = count = 0
    for key, root in project["mirrors"].items():
        for row in git(root, "ls-tree", "-rzl", pins[key], binary=True).split(b"\0")[:-1]:
            meta, path = row.split(b"\t", 1)
            mode, kind, oid, size = meta.split()
            name = key + "/" + path.decode()
            require(mode in (b"100644", b"100755") and kind == b"blob", "unsupported_file", name)
            if name in omitted:
                require(oid.decode() == omitted[name], "private_input_changed", name)
                missing.remove(name)
                continue
            count += 1
            total += int(size)
            require(total < limit and count <= 20000, "source_budget")
            yield root, name, int(mode[-3:], 8), oid, int(size)
    require(not missing, "private_input_changed", min(missing, default=""))


def source(project, pins, git):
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
    for row in entries(project, pins, git):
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
    if omitted:
        # Verify every omitted blob before creating any worktree.
        for _ in entries(project, bases, git):
            pass
    for key, folder in folders.items():
        hidden = [p.partition("/")[2] for p in omitted if p.startswith(key + "/")]
        flags = ["--no-checkout"] if hidden else []
        git(project["mirrors"][key], "worktree", "add", *flags, "-b", branch, str(folder), bases[key])
        if hidden:
            git(folder, "read-tree", bases[key])
            git(folder, "update-index", "--skip-worktree", "--", *hidden)
            git(folder, "checkout-index", "--all")
            require(not any((folder / path).exists() for path in hidden), "private_input_exposed")
