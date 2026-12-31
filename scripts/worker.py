#!/usr/bin/env python3
"""Enrolled worker. Only source copies cross to the workspace. Execution never inherits control credentials."""

import argparse
import base64
import fcntl
import hashlib
import json
import os
import platform
import re
import resource
import secrets
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path


def require(cond, reason):
    if not cond:
        raise RuntimeError(reason)


def private(p):
    st = p.lstat()
    require(
        stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077,
        "unsafe local credential",
    )
    return p.read_text().strip()


def atomic(p, obj):
    tmp = p.parent / secrets.token_hex(16)
    with tmp.open("x") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)
    sync_directory(p.parent)


def rpc(a, action, params, token=None, request=None):
    if a.host:
        require(re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9._@-]*", a.host), "invalid SSH alias")
        cmd = [
            "ssh",
            "-oStrictHostKeyChecking=yes",
            "-oBatchMode=yes",
            "-oClearAllForwardings=yes",
            "-T",
            a.host,
            "millwright",
            "worker-rpc",
        ]
    else:
        cmd = [a.local, "worker-rpc"]
    body = dict(
        schema=1,
        request=request or secrets.token_hex(16),
        target=a.instance,
        op=action,
        args=params,
        token=token or private(a.credential),
    )
    response = subprocess.run(cmd, capture_output=True, input=json.dumps(body).encode(), timeout=180)
    require(response.stdout, "transport unavailable")
    r = json.loads(response.stdout)
    require(r.get("ok"), r.get("reason", "remote failure"))
    require(r["instance"] == a.instance and r["request"] == body["request"], "wrong instance or request")
    return r["result"]


def git(p, repo, *args, data=None):
    require(re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]*", repo), "invalid repo id")
    tree = p / "source" / repo
    ctl = p / "git" / repo
    env = dict(
        HOME="/nonexistent",
        PATH=os.environ["PATH"],
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_DIR=str(ctl),
        GIT_WORK_TREE=str(tree),
        GIT_AUTHOR_NAME="Worker",
        GIT_AUTHOR_EMAIL="worker@example.invalid",
        GIT_COMMITTER_NAME="Worker",
        GIT_COMMITTER_EMAIL="worker@example.invalid",
    )
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
        cwd=tree,
        env=env,
        input=data,
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout.decode()


def inventory(p, limit=10 << 20, *, hashes=False):
    size = 0
    files = {}
    for f in (p / "source").rglob("*"):
        try:
            f.name.encode()
        except UnicodeEncodeError:
            raise RuntimeError("unsupported_path_encoding") from None
        require(not f.is_symlink() and f.name.lower() != ".git", "invalid entry")
        if f.is_dir():
            continue
        require(f.is_file() and f.stat().st_nlink == 1, "unsupported file")
        size += f.stat().st_size
        require(size <= limit, "source too large")
        if hashes:
            files[f.relative_to(p / "source").as_posix()] = [sha(f.read_bytes()), bool(f.stat().st_mode & 0o111)]
    return files


def checkout(p, receipt):
    (p / "git").mkdir()
    for name, data in receipt["files"].items():
        repo, rel = name.split("/", 1)
        f = Path(rel)
        require(
            repo in receipt["bases"]
            and re.fullmatch("[A-Za-z0-9][A-Za-z0-9._-]*", repo)
            and not f.is_absolute()
            and ".." not in f.parts
            and ".git" not in rel.lower().split("/"),
            "unsafe source path",
        )
        target = p / "source" / repo / f
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as out:
            out.write(base64.b64decode(data, validate=True))
        target.chmod(0o700 if receipt.get("modes", {}).get(name) else 0o600)
    inventory(p)
    for repo in receipt["bases"]:
        git(p, repo, "init", "-b", "local")
        git(p, repo, "add", "-f", ".")
        git(p, repo, "commit", "--allow-empty", "-m", "immutable input")
    atomic(p / "context.json", receipt["context"])


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sha(value):
    return hashlib.sha256(value).hexdigest()


def fingerprint(value):
    return sha(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def read_chunk(a, receipt, index, token=None):
    identity = {k: receipt[k] for k in ("attempt", "fence", "manifest")}
    require(time.time() < receipt["expires"], "stale lease")
    res = rpc(a, "worker.chunk", dict(identity, index=index), token=token)
    require(res.pop("attempt") == identity["attempt"] and res.pop("manifest") == identity["manifest"]
            and res.pop("index") == index, "wrong transfer")
    require(time.time() < receipt["expires"], "stale lease")
    if index == "ready":
        require(set(res) == {"verified"} and res["verified"] is True, "incomplete transfer")
    return res


def index_checkout(a, p, receipt, requested):
    # A private pending request owns the staging area. Never merge partial input
    # with a source tree the editor may have touched.
    m = read_chunk(a, receipt, "manifest")
    size = m["total"]
    part = m["part"]
    require(fingerprint(m) == receipt["manifest"] and m["version"] == 1 and part == 2 << 20,
            "invalid manifest")
    require(0 <= size <= receipt["limit"] <= requested << 20 <= 96 << 20
            and len(m["blocks"]) == (size + part - 1) // part and len(m["files"]) <= 20000,
            "invalid transfer limits")
    expected, total = {}, 0
    for name, length, checksum, mode in m["files"]:
        repo, sep, rel = name.partition("/")
        require(sep and re.fullmatch("[A-Za-z0-9][A-Za-z0-9._-]*", repo) and repo in receipt["bases"]
                and all(item.lower() not in ("", ".", "..", ".git") for item in rel.split("/"))
                and name not in expected and type(length) is int and length >= 0 and type(mode) is bool,
                "invalid source inventory")
        expected[name] = [checksum, mode]
        total += length
    require(total == size, "invalid source size")
    parts = p / "parts"
    build = p / "building"
    if not os.path.lexists(p / "source"):
        require(shutil.disk_usage(p).free > 4 * size + 4096 * len(expected) + (64 << 20), "worker disk pressure")
        parts.mkdir(mode=0o700, exist_ok=True)
        require(not parts.is_symlink(), "invalid staging directory")
        for i, checksum in enumerate(m["blocks"]):
            dest = parts / str(i)
            length = min(part, size - part*i)
            if os.path.lexists(dest):
                st = dest.lstat()
                require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, "invalid staged part")
                if st.st_size == length and sha(dest.read_bytes()) == checksum:
                    continue
            data = base64.b64decode(read_chunk(a, receipt, i)["data"], validate=True)
            require(len(data) == length and sha(data) == checksum, "corrupt transfer")
            tmp = parts / "incoming"
            tmp.unlink(missing_ok=True)
            with tmp.open("xb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, dest)
            sync_directory(parts)
        # Rebuild only private, unpublished intermediates, never the visible source.
        for path in (build, p / "git"):
            if os.path.lexists(path):
                shutil.rmtree(path)
        build.mkdir(mode=0o700)
        (build / "git").mkdir()
        for repo in receipt["bases"]:
            require(re.fullmatch("[A-Za-z0-9][A-Za-z0-9._-]*", repo), "invalid repo id")
            (build / "source" / repo).mkdir(parents=True)
        position, chunk = 0, b""
        for name, length, checksum, mode in m["files"]:
            target = build / "source" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            remaining = length
            file_hash = hashlib.sha256()
            with target.open("xb") as out:
                while remaining:
                    number, offset = divmod(position, part)
                    if not offset:
                        block = parts / str(number)
                        require(not block.is_symlink() and block.stat().st_size <= part, "invalid staged part")
                        chunk = block.read_bytes()
                        require(sha(chunk) == m["blocks"][number], "corrupt transfer")
                    segment = chunk[offset:offset+remaining]
                    require(segment, "short transfer")
                    out.write(segment)
                    file_hash.update(segment)
                    position += len(segment)
                    remaining -= len(segment)
                require(file_hash.hexdigest() == checksum, "source mismatch")
                os.fchmod(out.fileno(), 0o700 if mode else 0o600)
        for repo in receipt["bases"]:
            git(build, repo, "init", "-b", "local")
            git(build, repo, "add", "-f", ".")
            git(build, repo, "commit", "--allow-empty", "-m", "immutable input")
        os.rename(build / "git", p / "git")
        sync_directory(p)
        source = build / "source"
    else:
        source = p / "source"
    require(not source.is_symlink() and source.is_dir(), "invalid source")
    actual = inventory(source.parent, receipt["limit"], hashes=True)
    require(actual == expected, "source mismatch")
    read_chunk(a, receipt, "ready")
    if source != p / "source":
        require(not os.path.lexists(p / "source"), "source exists")
        os.rename(source, p / "source")
        sync_directory(p)
    atomic(p / "context.json", receipt["context"])
    if parts.exists():
        shutil.rmtree(parts)
    if build.exists():
        build.rmdir()
    return expected


def same_request(a, saved):
    for key in ("ticket", "expected"):
        value = getattr(a, key, None)
        require(value is None or saved[key] == value, "different ticket or revision")


def confirmation(p, lease, files, binding):
    heads = {}
    for repo in lease["bases"]:
        for path in (p / "source" / repo, p / "git" / repo):
            require(path.is_dir() and path.resolve() == path, "invalid checkout")
        try:
            heads[repo] = git(p, repo, "rev-parse", "--verify", "HEAD^{commit}").strip()
        except subprocess.CalledProcessError:
            raise RuntimeError("invalid checkout") from None
    return fingerprint([binding, lease, private(p / "context.json"), heads, files])


def confirmed_checkout(a, p):
    # A reply can be lost after pending was removed. Inspect the existing
    # checkout only. Never start another attempt or reconstruct edited files.
    original = private(p / "lease")
    lease = json.loads(original)
    saved = lease.pop("confirmation", None)
    require(saved and lease.get("manifest"), "no confirmed chunked checkout")
    same_request(a, lease)
    require(lease["instance"] == a.instance and 0 < lease["limit"] <= 96 << 20, "different checkout")
    token = private(a.credential)

    def unchanged():
        require(not os.path.lexists(p / "receipt"), "already returned")
        require((p / "source").is_dir() and not (p / "source").is_symlink(), "invalid source")
        files = inventory(p, lease["limit"], hashes=True)
        require(confirmation(p, lease, files, sha(token.encode())) == saved, "checkout changed")
        require(private(a.credential) == token and private(p / "lease") == original, "checkout changed")
        require(time.time() < lease["expires"], "stale lease")

    unchanged()
    read_chunk(a, lease, "ready", token)
    # The commit ID alone does not prove that the private index and the
    # original objects needed to construct a return patch are still usable.
    for repo in lease["bases"]:
        try:
            git(p, repo, "diff", "--cached", "--quiet", "--no-ext-diff", "--no-textconv", "HEAD", "--")
            git(p, repo, "fsck", "--full", "--no-reflogs", "--no-dangling", "HEAD")
        except subprocess.CalledProcessError:
            raise RuntimeError("invalid checkout") from None
    unchanged()
    return dict(lease, confirmation=saved)


def acquire(a, p):
    # Serialize retries of one local destination. The server independently
    # authenticates the worker and checks the lease for every chunk.
    fd = os.open(p, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if a.action == "retry" and not os.path.lexists(p / "pending"):
            return confirmed_checkout(a, p)
        q = json.loads(private(p / "pending"))
        same_request(a, q["args"])
        mode = q.get("op", "worker.pull")
        require(mode in ("worker.pull", "worker.checkout"), "unknown transfer")
        token = private(a.credential)
        if "op" in q:
            require(q.get("instance") == a.instance and q.get("binding") == sha(token.encode()),
                    "different worker or controller")
        receipt = rpc(a, mode, q["args"], token=token, request=q["request"])
        require(receipt["expires"] > time.time(), "stale lease")
        lease = dict(attempt=receipt["attempt"], fence=receipt["fence"], expires=receipt["expires"],
                     bases=receipt["bases"], instance=a.instance)
        if mode == "worker.checkout":
            files = index_checkout(a, p, receipt, q["args"]["mib"])
            lease.update(manifest=receipt["manifest"], limit=receipt["limit"],
                         ticket=q["args"]["ticket"], expected=q["args"]["expected"])
            lease["confirmation"] = confirmation(p, lease, files, q["binding"])
        else:
            checkout(p, receipt)
        require(receipt["expires"] > time.time(), "stale lease")
        atomic(p / "lease", lease)
        (p / "pending").unlink()
        sync_directory(p)
        return lease
    finally:
        os.close(fd)


def work(a):
    if a.chunked_mib is not None:
        require(a.action in ("pull", "run") and 1 <= a.chunked_mib <= 96, "invalid transfer limit")
    if a.action == "join":
        require(a.invitation, "specify --invitation")
        if not a.credential.exists():
            with a.credential.open("x") as f:
                f.write(secrets.token_hex(32) + "\n")
        fresh = private(a.credential)
        return rpc(a, "join", {}, "invite:" + private(a.invitation) + ":" + fresh)
    identity = [
        platform.node(),
        platform.machine(),
        platform.platform(),
        os.getuid(),
        os.cpu_count(),
        resource.getrlimit(resource.RLIMIT_NOFILE),
        platform.python_version(),
        subprocess.check_output(["git", "--version"]).decode(),
        hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    ]
    heartbeat = rpc(
        a, "worker.heartbeat", dict(fingerprint=hashlib.sha256(json.dumps(identity).encode()).hexdigest())
    )
    if a.action == "heartbeat":
        return heartbeat
    require(a.workspace, "specify --workspace")
    p = a.workspace.resolve()
    require(not a.credential.resolve().is_relative_to(p), "credential cannot be in workspace")
    if a.action in ("pull", "run"):
        require(a.ticket and a.expected, "specify --ticket and --expected")
        p.mkdir(mode=0o700)
        args = dict(ticket=a.ticket, expected=a.expected)
        if a.chunked_mib:
            args["mib"] = a.chunked_mib
        atomic(p / "pending", dict(request=secrets.token_hex(16), args=args,
                                   instance=a.instance, binding=sha(private(a.credential).encode()),
                                   op="worker.checkout" if a.chunked_mib else "worker.pull"))
    if a.action in ("pull", "run", "retry"):
        lease = acquire(a, p)
        if a.action != "run":
            return dict(attempt=lease["attempt"], expires=lease["expires"], source=str(p / "source"))
        require(a.patch and a.repo in lease["bases"], "specify --patch and --repo")
        git(p, a.repo, "apply", "--whitespace=error", "-", data=a.patch.read_bytes())
    require(not os.path.lexists(p / "pending"), "incomplete transfer")
    lease = json.loads(private(p / "lease"))
    require(lease["instance"] == a.instance and lease["expires"] > time.time(), "stale lease")
    inventory(p, lease.get("limit", 10 << 20))
    # An index can contain names that this filesystem cannot represent.
    # Check all components before staging could silently drop such an entry.
    for repo in lease["bases"]:
        try:
            git(p, repo, "ls-files", "-z")
        except UnicodeDecodeError:
            raise RuntimeError("unsupported_path_encoding") from None
    patches = {}
    for repo in lease["bases"]:
        git(p, repo, "add", "-f", "-A", ".")
        patch = git(p, repo, "diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv")
        if patch:
            patches[repo] = patch
    require(patches, "no change")
    contents = {
        item.relative_to(p / "source").as_posix(): [
            hashlib.sha256(item.read_bytes()).hexdigest(), bool(item.stat().st_mode & 0o111)
        ]
        for item in (p / "source").rglob("*") if item.is_file()
    }
    tree = hashlib.sha256(json.dumps(contents, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    args = dict(attempt=lease["attempt"], fence=lease["fence"], patches=patches, tree=tree)
    if a.prediction:
        file = a.prediction
        require(file.resolve() != a.credential.resolve() and not file.resolve().is_relative_to(p / "source")
                and file.lstat().st_size <= 65536, "invalid prediction path")
        args["prediction"] = json.loads(private(file))
    rid = hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()
    result = rpc(a, "worker.return", args, request=rid)
    atomic(p / "receipt", result)
    return result


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("join", "heartbeat", "pull", "retry", "return", "run"))
    transport = cli.add_mutually_exclusive_group(required=True)
    transport.add_argument("--host")
    transport.add_argument("--local", metavar="BINARY")
    cli.add_argument("--instance", required=True)
    cli.add_argument("--credential", type=Path, required=True)
    cli.add_argument("--invitation", type=Path)
    cli.add_argument("--ticket")
    cli.add_argument("--expected", type=int)
    cli.add_argument("--workspace", type=Path)
    cli.add_argument("--patch", type=Path)
    cli.add_argument("--prediction", type=Path, help="Private JSON check forecasts for this return, outside source")
    cli.add_argument("--repo", default="app")
    cli.add_argument("--chunked-mib", type=int, help="Opt into resumable pull or run with this source ceiling")
    return cli


def main():
    os.umask(0o077)
    try:
        print(json.dumps(work(parser().parse_args())))
    except RuntimeError as e:
        print(json.dumps(dict(error=str(e))))
        return 1
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as e:
        print(json.dumps(dict(error=type(e).__name__)))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
