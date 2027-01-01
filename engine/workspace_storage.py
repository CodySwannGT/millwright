"""Reversible local storage for settled controller checkouts. No branch or index updates."""

import fcntl
import os
from pathlib import Path
import shutil
import stat

import agents
import delivery
import economy
import workspace_recovery
from core import digest, require, safe


def committed(c, w):
    """Compare with the candidate, independently of the worktree and its index flags."""
    project = c.need("project", w["project"])
    require(w.get("candidate") and not w.get("removed"), "missing_candidate")
    candidate = c.need("candidate", w["candidate"])
    pins = candidate["pins"]
    require(candidate["attempt"] == w["id"] and candidate["ticket"] == w["ticket"]
            and candidate["project"] == w["project"] and candidate["bases"] == w["bases"]
            and set(pins) == set(w["paths"]) == set(project["mirrors"]), "workspace_changed")
    for repo, path in w["paths"].items():
        root = c.home / "workspaces" / safe(w["id"]) / safe(repo)
        require(str(root) == path and root.resolve() == root and root.is_dir()
                and root.stat().st_dev == c.home.stat().st_dev, "workspace_changed")
        raw = workspace_recovery.link(c, project, w, repo, pins[repo])
        gitfile = root / ".git"
        require(not gitfile.is_symlink() and gitfile.is_file() and gitfile.stat().st_nlink == 1
                and gitfile.read_bytes() == raw, "workspace_changed")
        mirror = Path(project["mirrors"][repo])
        require(not os.path.lexists(mirror / "objects/info/alternates")
                and not os.path.lexists(mirror / "shallow"), "external_objects")
        require(not delivery.git(root, "diff-index", "--cached", "--raw", pins[repo], "--")
                and not delivery.git(root, "stash", "list"), "workspace_changed")
    data = delivery.source(project, pins)
    files = {k: [digest(b), bool(mode & 0o111)] for k, (mode, b) in data.items()}
    require(bool(files) and sum(len(b) for _, b in data.values()) <= w.get("source_limit", 96 << 20),
            "workspace_limit")
    for key in files:
        rel = key.partition("/")[2]
        require(rel and not set(rel.split("/")) & {"", ".", "..", ".git"}, "unsafe_file")
    identity = dict(pins=pins, digest=digest(files))
    if w.get("storage"):
        require(w["storage"]["source"] == identity, "workspace_changed")
    return identity, files, data


def archive(c, w):
    """Emit a complete, ordinary worktree even when storage conversion was interrupted."""
    _, files, data = committed(c, w)
    inspect(c, w, files, data)
    return files, data


def relocated(c, w, recorded):
    """A full checkout from the archive is independently verified before clearing the marker."""
    _, files, _ = committed(c, w)
    visible = agents.workspace_tree(w)
    require(digest(visible) == recorded, "WORKSPACE_DRIFT")
    if visible == files:
        w = dict(w)
        w.pop("storage")
    else:
        # An older reader might copy a deliberately compact workspace as-is.
        require(not visible and w["storage"]["state"] == "compact", "WORKSPACE_DRIFT")
    return w


def settled(c, w):
    job = c.need("attempt", w["id"])
    t = c.need("ticket", w["ticket"])
    r = c.need("reservation", w["id"])
    require(t["state"] in ("completed", "cancelled", "rejected") and not t.get("attempt") and not t.get("hold")
            and job["ticket"] == t["id"] and job["state"] != "active" and not job.get("launching")
            and r["status"] == "settled", "workspace_busy")
    return [job["rev"], t["rev"], r["rev"], c.need("project", w["project"])["rev"],
            c.get("allowance", "factory", {}).get("rev"), c.get("allowance", "project-" + w["project"], {}).get("rev")]


def matches(item, expected, size):
    meta = item.lstat()
    require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 and meta.st_uid == os.getuid() and meta.st_size == size
            and not meta.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
            and bool(meta.st_mode & 0o111) == expected[1], "workspace_changed")
    with os.fdopen(os.open(item, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as f:
        require(os.fstat(f.fileno()) == meta and digest(f.read(size + 1)) == expected[0], "workspace_changed")
        last = item.lstat()
        require(os.path.samestat(meta, last) and last.st_ctime_ns == meta.st_ctime_ns, "workspace_changed")
    return meta


def target(w, name):
    repo, _, rel = name.partition("/")
    path = Path(w["paths"][repo]) / rel
    require(path.resolve() == path, "workspace_changed")
    return path


def inspect(c, w, files, data):
    """A killed expansion may leave its private temporary file, possibly linked into place."""
    import delivery_checks as checks

    present, staged = {}, {}
    parent = c.home / "workspaces" / w["id"]
    state = (w.get("storage") or {}).get("state", "expanded")
    for item in parent.iterdir():
        if item.name in w["paths"]:
            continue
        require(state == "changing" and item.name.startswith(".restore-"), "workspace_changed")
        staged[item.name] = item
    require(len(staged) <= 1, "workspace_changed")
    scratch = None
    for name, expected in files.items():
        path = target(w, name)
        raw = data[name][1]
        require(not checks.PRIVATE.search(name.partition("/")[2]) and not checks.SECRET.search(raw), "private_file")
        tmp = staged.pop(".restore-" + digest(name.encode()), None) if staged else None
        if tmp is not None:
            st = tmp.lstat()
            paired = os.path.lexists(path) and os.path.samestat(st, path.lstat())
            require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == (2 if paired else 1)
                    and st.st_size <= len(raw) and raw.startswith(tmp.read_bytes()), "workspace_changed")
            if w["storage"]["mode"] == "compact":
                require(not paired and st.st_size == len(raw) and bool(st.st_mode & 0o111) == expected[1],
                        "workspace_changed")
            scratch = tmp
            if paired:
                require(st.st_size == len(raw) and bool(st.st_mode & 0o111) == expected[1], "workspace_changed")
                present[name] = st
                continue
        if os.path.lexists(path):
            present[name] = matches(path, expected, len(raw))
    require(not staged, "workspace_changed")
    # Reject ignored, untracked or linked inputs, including unexpected empty directories.
    allowed = set()
    for name in files:
        p = Path(name)
        allowed.update(str(d) for d in p.parents if d.parts)
    visible = set()
    for repo, root in w["paths"].items():
        for here, dirs, items in os.walk(root, onerror=raise_io):
            for n in dirs:
                p = Path(here) / n
                require(not p.is_symlink() and str(p.relative_to(parent)) in allowed, "workspace_changed")
            for n in items:
                p = Path(here) / n
                if p != Path(root) / ".git":
                    relative = str(p.relative_to(parent))
                    require(relative in present, "workspace_changed")
                    visible.add(relative)
    require(visible == set(present), "workspace_changed")
    require(state == "changing" or set(present) == set(files)
            or (state == "compact" and not present), "workspace_changed")
    return present, scratch


def raise_io(exc):
    raise exc


def apply(c, w, files, data, mode, present, reserve, guard):
    parent = c.home / "workspaces" / w["id"]
    touched = set()
    if mode == "compact":
        for name in present:
            guard()
            path = target(w, name)
            # Move into the owner directory and recheck the exact inode before releasing it.
            before = matches(path, files[name], len(data[name][1]))
            tmp = parent / (".restore-" + digest(name.encode()))
            require(not os.path.lexists(tmp), "workspace_changed")
            os.rename(path, tmp)
            require(os.path.samestat(before, matches(tmp, files[name], len(data[name][1]))), "workspace_changed")
            tmp.unlink()
            touched.add(path.parent)
    else:
        for name in sorted(files.keys() - present.keys()):
            guard()
            path = target(w, name)
            raw = data[name][1]
            require(shutil.disk_usage(c.home).free >= reserve + len(raw), "storage_pressure")
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = parent / (".restore-" + digest(name.encode()))
            with tmp.open("xb") as f:
                os.fchmod(f.fileno(), 0o700 if files[name][1] else 0o600)
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            matches(tmp, files[name], len(data[name][1]))
            os.link(tmp, path)
            tmp.unlink()
            touched.add(path.parent)
        require(shutil.disk_usage(c.home).free >= reserve, "storage_pressure")
    for folder in touched | {parent}:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def change(c, a):
    require(c.role == c.actor == "owner" and set(a) <= {"attempt", "mode", "approve", "reserve"}, "denied")
    key = safe(a["attempt"])
    mode = a["mode"]
    require(mode in ("compact", "expanded"), "invalid_mode")
    w = c.need("workspace", key)
    later = c.need("project", w["project"])["mirrors"].keys() - w["paths"].keys()
    require(mode != "compact" or not later, "older_than_project", ", ".join(sorted(later)) + " joined the project after this folder was "
            "made. Compacted, it would keep an older version from backing up the factory. Remove it with git.prune instead.")
    revisions = settled(c, w)
    parent = c.home / "workspaces" / key
    require(parent.resolve() == parent and parent.is_dir(), "workspace_changed")
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            require(False, "workspace_busy")
        return locked(c, a, w, revisions, mode)
    finally:
        os.close(fd)


def locked(c, a, w, revisions, mode):
    key = w["id"]

    def guard(record):
        require(c.need("workspace", key) == record and revisions == settled(c, record), "stale_storage")

    # The shared authority and checkout locks survive the SQLite commit. Keep the
    # scheduler and status available throughout the large object and file reads.
    if not c.snapshot:
        c.unlock()
    reserve = a.get("reserve", 0)
    require(type(reserve) is int and 0 <= reserve < 2**63, "invalid_reserve")
    reserve = max(reserve, economy._policy(c, w["project"]).get("reserve_disk", 256 << 20))
    source, files, data = committed(c, w)
    present, scratch = inspect(c, w, files, data)
    state = (w.get("storage") or {}).get("state", "expanded")
    # After a full archive restore by an older release the marker may still be present.
    if state == "compact" and present:
        state = "restored"
    fs = os.statvfs(c.home)
    block = fs.f_frsize
    amount = sum(len(raw) for _, raw in data.values())
    require(block > 0, "unknown_volume")
    # Overestimate parent metadata by charging a block for each path component per file.
    sizes = {k: ((len(raw) + block - 1) // block + len(Path(k).parts)) * block
             for k, (_, raw) in data.items()}
    need = sum(sizes[k] for k in files.keys() - present.keys())
    available = fs.f_bavail * block
    change_needed = state != mode
    ready = not change_needed or available >= reserve + (need if mode == "expanded" else 0)
    summary = dict(attempt=key, ticket=w["ticket"], candidate=w["candidate"], source=source,
                   state=state, mode=mode, files=len(files), bytes=amount, present=len(present),
                   allocated=sum(m.st_blocks * 512 for m in present.values()), reserve=reserve,
                   expansion_bytes=need, full_expansion_bytes=sum(sizes.values()), revision=w["rev"],
                   change=change_needed, ready=ready)
    plan = digest([c.instance, summary, w["metadata"], revisions, sorted(present), bool(scratch)])
    if not c.snapshot:
        c.lock()
    guard(w)
    if "approve" not in a:
        return dict(summary, plan=plan, available=available)
    if not change_needed:
        receipt = c.need("workspace_storage", key)
        require(receipt["plan"] == a["approve"] and receipt["state"] == mode
                and receipt["reserve"] == reserve and receipt["revision"] == w["rev"]
                and receipt["source"] == source, "stale_storage")
        return receipt
    require(a["approve"] == plan, "stale_storage")
    require(ready and shutil.disk_usage(c.home).free >= reserve, "storage_pressure")
    # Only the already durable direction identifies an interrupted temporary file.
    # Reconcile it under that intent before a later approval can reverse direction.
    if scratch:
        scratch.unlink()
    # A controller failure leaves the intent and can never turn a partial checkout into a new draft.
    transition = dict(state="changing", mode=mode, plan=plan, source=source)
    pending = c.put("workspace", key, dict(w, storage=transition), w["rev"])
    c.unlock()
    require(source == committed(c, pending)[0], "stale_storage")
    observed, temp = inspect(c, pending, files, data)
    require(set(observed) == set(present) and temp is None, "workspace_changed")

    def current():
        guard(pending)

    current()
    apply(c, pending, files, data, mode, present, reserve, current)
    require(source == committed(c, pending)[0], "workspace_changed")
    final = dict(pending)
    if mode == "compact":
        final["storage"] = dict(state=mode, source=source)
    else:
        final.pop("storage")
    checked, temp = inspect(c, final, files, data)
    require(not temp and agents.workspace_tree(final) == (files if mode == "expanded" else {}), "workspace_changed")
    c.lock()
    current()
    written = c.put("workspace", key, final, pending["rev"])
    return c.put("workspace_storage", key, dict(summary, plan=plan, state=mode, revision=written["rev"],
                 present=len(checked), allocated_after=sum(m.st_blocks * 512 for m in checked.values())))
