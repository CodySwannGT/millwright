"""Offline retirement verifier for a stopped installation. No service, shell or provider authority."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import Error, canonical, digest, now, require, uid
from ops import BACKUP_DIRS, private, write

DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def sha(path):
    s = path.lstat()
    require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1, "UNSAFE_FILE")
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def identity(s):
    return [s.st_dev, s.st_ino]


def boundary(home):
    require(home.is_absolute() and home.resolve() == home and len(home.parts) >= 4
            and not Path.home().resolve().is_relative_to(home)
            and not Path(__file__).resolve().is_relative_to(home)
            and not home.is_mount(), "UNSAFE_HOME")
    parent = home.parent.stat()
    require(parent.st_uid == os.getuid() and not parent.st_mode & 0o022, "UNSAFE_PARENT")


def inventory(root, *, checkpoint=False, delete=None):
    """Traverse the actual directory descriptors. Never delete a name taken from a document."""
    dev = os.fstat(root).st_dev
    result = {}

    def visit(fd, prefix):
        for name in sorted(os.listdir(fd)):
            path = prefix + name
            key = digest(path)
            s = os.stat(name, dir_fd=fd, follow_symlinks=False)
            require(s.st_dev == dev and s.st_uid == os.getuid(), "UNSAFE_OWNER")
            directory = stat.S_ISDIR(s.st_mode)
            require(directory or (stat.S_ISREG(s.st_mode) and s.st_nlink == 1), "UNSAFE_ENTRY")
            if checkpoint and path in ("state.db-shm", "state.db-wal"):
                require(path.endswith("-shm") or not s.st_size, "UNCHECKPOINTED")
                continue
            child = os.open(name, DIRECTORY if directory else FILE, dir_fd=fd)
            try:
                require(identity(os.fstat(child)) == identity(s), "TREE_CHANGED")
                if directory:
                    row = [*identity(s), "directory"]
                else:
                    with os.fdopen(child, "rb", closefd=False) as stream:
                        row = [*identity(s), hashlib.file_digest(stream, "sha256").hexdigest()]
                result[key] = row
                if delete is not None:
                    require(delete.get(key) == row, "TREE_CHANGED")
                if directory:
                    visit(child, path + "/")
            finally:
                os.close(child)
            if delete is not None:
                require(identity(os.stat(name, dir_fd=fd, follow_symlinks=False)) == identity(s), "TREE_CHANGED")
                (os.rmdir if directory else os.unlink)(name, dir_fd=fd)
    visit(root, "")
    return result


def check_scope(c):
    """Decline enrollment in automatic disposal when the owner must first resolve other assets."""
    boundary(c.home)
    require(not (c.home / "mw.sock").exists(), "STOP_CONTROLLER_FIRST")
    require(not any(e.get("state") == "ready" for e in c.all("environment")), "DRAIN_FIRST")
    require(not any(r.get("state") in ("canary", "active", "installing") or r.get("restoring") for r in c.all("release")),
            "DRAIN_FIRST")
    for path in c.home.rglob("*"):
        rel = path.relative_to(c.home)
        require(not path.is_symlink(), "UNSAFE_ENTRY")
        if path.is_dir():
            continue
        if rel.parts[0] in ("artifacts", "archive"):
            require(len(rel.parts) == 2 and sha(path) == path.name, "UNOWNED_MATERIAL")
        if str(rel) == "logs/scheduler.jsonl":
            require(sha(path) == c.get("telemetry","scheduler",{}).get("sha256"), "UNOWNED_MATERIAL")
        if rel.parts[0] in BACKUP_DIRS or str(rel) in (
            "state.db", "state.db-wal", "state.db-shm", "writer.json", "controller.lock",
            "logs/scheduler.jsonl", "keys/release.pem", "keys/migration.age",
        ):
            continue
        if rel.parts[0] == "keys" and any(g.get("file") == path.name for g in c.all("grant")):
            continue
        raise Error("UNOWNED_MATERIAL", "Move operator files to separate custody before retirement")
    fd = os.open(c.home, DIRECTORY)
    try:
        inventory(fd)
    finally:
        os.close(fd)


def plan(c, a):
    deadline = a.get("retain_until")
    require(deadline is None or type(deadline) is int and 0 <= deadline < 2**63, "INVALID_RETENTION")
    if deadline is not None:
        check_scope(c)
    return dict(id=uid(), retain_until=deadline, issued=now())


def seal(c, rec, auth, policy, exported):
    # The registry and SQLite are already retired. Persist a private, externally pinned manifest.
    receipt = dict(policy, instance=c.instance, sha256=rec["sha256"], home=digest(str(c.home)),
                   authority=auth["path"], prior=digest(auth["token"]), root=identity(c.home.lstat()))
    if policy["retain_until"] is not None:
        require(c.db.execute("pragma wal_checkpoint(truncate)").fetchone()[0] == 0, "UNCHECKPOINTED")
        fd = os.open(c.home, DIRECTORY)
        try:
            tree = inventory(fd, checkpoint=True)
        finally:
            os.close(fd)
        for path in c.home.rglob("*"):
            rel = path.relative_to(c.home)
            if rel.parts[0] in BACKUP_DIRS and path.is_file():
                require(exported.get(str(rel)) == tree[digest(str(rel))][-1], "EXPORT_INCOMPLETE")
        receipt.update(tree=tree)
    sidecar = Path(rec["output"] + ".retirement.json")
    write(sidecar, canonical(receipt), True)
    seal = sha(sidecar)
    write(Path(auth["path"]).with_name(policy["id"] + ".policy"), seal, True)
    return dict(rec, retirement=dict(policy, manifest=str(sidecar), digest=seal))


def custody(auth, meta, archive, new):
    """Only the successful restore path calls this after taking ownership and verifying the journal."""
    policy = meta.get("retirement")
    if not policy:
        return
    key = policy["id"]
    require(re.fullmatch("[0-9a-f]{32}", key), "INVALID_RETIREMENT")
    receipt = dict(id=key, instance=meta["instance"], sha256=archive, prior=meta["fence"],
                   owner=digest(new["token"]), received=now())
    write(auth.with_name(key + ".custody"), canonical(receipt), True)


def run(args):
    home = Path(args.home)
    boundary(home)
    export = Path(args.export)
    require(export.resolve() == export and not export.is_relative_to(home), "UNSAFE_EXPORT")
    manifest = Path(str(export) + ".retirement.json")
    manifest_data = manifest.read_bytes()
    require(digest(manifest_data) == args.manifest_sha256 and sha(manifest) == args.manifest_sha256,
            "MANIFEST_DRIFT")
    m = json.loads(manifest_data)
    require(m["instance"] == args.instance and m["home"] == digest(str(home)), "INSTANCE_MISMATCH")
    require(sha(export) == m["sha256"], "BACKUP_MISMATCH")
    key = m["id"]
    require(re.fullmatch("[0-9a-f]{32}", key), "INVALID_RETIREMENT")
    auth = Path(m["authority"])
    require(auth.resolve() == auth and auth.parent.name == ".mw-fences" and not auth.is_relative_to(home)
            and private(auth.with_name(key + ".policy")) == args.manifest_sha256, "POLICY_MISMATCH")
    require(m["retain_until"] is not None and now() >= max(m["issued"], m["retain_until"]), "RETAINED")
    accepted = auth.with_name(key + ".custody")
    require(accepted.exists(), "CUSTODY_REQUIRED")
    ack = json.loads(private(accepted))
    require(all(ack[k] == m[k] for k in ("id","sha256","prior","instance"))
            and ack["owner"] != m["prior"], "CUSTODY_REQUIRED")
    output = Path(str(export) + ".removed.json")
    with auth.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(lock.read().decode() == ack["owner"], "WRITER_DRIFT")
        return dispose(home, m, args, output, ack)


def dispose(home, m, args, output, ack):
    key = m["id"]
    holding = home.parent / (".mw-retiring-" + key)
    confirm = "remove:" + m["instance"] + ":" + key
    if output.exists():
        proof = json.loads(private(output))
        require(proof.get("manifest") == args.manifest_sha256 and not home.exists()
                and not holding.exists(), "REUSE_DETECTED")
        return proof
    if args.confirm:
        require(args.confirm == confirm, "CONFIRMATION_MISMATCH")
    for name in ("migration.age", "release.pem"):
        retained = m["tree"].get(digest("keys/" + name))
        if retained:
            require(args.escrow, "KEY_CUSTODY_REQUIRED")
            target = Path(args.escrow) / name
            require(not target.resolve().is_relative_to(home) and not target.resolve().is_relative_to(holding)
                    and private(target) and sha(target) == retained[-1], "KEY_CUSTODY_REQUIRED")
    interrupted = holding.exists()
    selected = holding if interrupted else home
    require(not interrupted or not home.exists(), "REUSE_DETECTED")
    require(not selected.is_symlink() and identity(selected.lstat()) == m["root"]
            and not selected.lstat().st_mode & 0o077, "HOME_REPLACED")
    parent = os.open(home.parent, DIRECTORY)
    root = os.open(selected.name, DIRECTORY, dir_fd=parent)
    try:
        require(identity(os.fstat(root)) == m["root"], "HOME_REPLACED")
        observed = inventory(root)
        require(observed == m["tree"] or interrupted and observed.items() <= m["tree"].items(), "TREE_CHANGED")
        if not args.confirm:
            return dict(status="eligible", instance=m["instance"], entries=len(observed),
                        confirmation=confirm, custody=ack["received"], retain_until=m["retain_until"])
        if not interrupted:
            require(not holding.is_symlink() and not holding.exists(), "REUSE_DETECTED")
            os.rename(home.name, holding.name, src_dir_fd=parent, dst_dir_fd=parent)
        require(identity(os.stat(holding.name, dir_fd=parent, follow_symlinks=False)) == m["root"], "HOME_REPLACED")
        inventory(root, delete=m["tree"])
        require(not os.listdir(root), "REMOVAL_INCOMPLETE")
        os.rmdir(holding.name, dir_fd=parent)
        os.fsync(parent)
        require(not home.exists() and not holding.exists(), "REMOVAL_INCOMPLETE")
        proof = dict(status="removed", scope="installation files only", removed_at=now(),
                     manifest=args.manifest_sha256, instance=m["instance"], sha256=m["sha256"],
                     custody=digest(ack), entries=len(m["tree"]))
        write(output, canonical(proof), True)
        require(json.loads(private(output)) == proof, "READBACK_FAILED")
        return proof
    finally:
        os.close(root)
        os.close(parent)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("home","instance","export","manifest-sha256","confirm","escrow"):
        parser.add_argument("--"+name, required=name not in ("confirm","escrow"))
    try:
        print(canonical(run(parser.parse_args())))
    except (Error, OSError, ValueError, KeyError, TypeError) as exc:
        print(canonical(dict(status="held",reason=getattr(exc, "code", type(exc).__name__))))
        raise SystemExit(1)
