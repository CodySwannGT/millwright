#!/usr/bin/env python3
"""Enrolled worker. Only source copies cross to the workspace. Execution never inherits control credentials."""

import argparse
import base64
import hashlib
import json
import os
import platform
import re
import resource
import secrets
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
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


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


def inventory(p):
    size = 0
    for f in (p / "source").rglob("*"):
        require(not f.is_symlink() and f.name.lower() != ".git", "invalid entry")
        if f.is_dir():
            continue
        require(f.is_file() and f.stat().st_nlink == 1, "unsupported file")
        size += f.stat().st_size
        require(size <= 10 * 1024 * 1024, "source too large")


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


def work(a):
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
        p.mkdir()
        args = dict(ticket=a.ticket, expected=a.expected)
        rid = secrets.token_hex(16)
        atomic(p / "pending", dict(request=rid, args=args))
    if a.action in ("pull", "run", "retry"):
        q = json.loads(private(p / "pending"))
        receipt = rpc(a, "worker.pull", q["args"], request=q["request"])
        require(receipt["expires"] > time.time(), "stale lease")
        atomic(
            p / "lease",
            dict(
                attempt=receipt["attempt"],
                fence=receipt["fence"],
                expires=receipt["expires"],
                bases=receipt["bases"],
                instance=a.instance,
            ),
        )
        checkout(p, receipt)
        require(receipt["expires"] > time.time(), "stale lease")
        (p / "pending").unlink()
        if a.action != "run":
            return dict(attempt=receipt["attempt"], expires=receipt["expires"], source=str(p / "source"))
        require(a.patch and a.repo in receipt["bases"], "specify --patch and --repo")
        git(p, a.repo, "apply", "--whitespace=error", "-", data=a.patch.read_bytes())
    lease = json.loads(private(p / "lease"))
    require(lease["instance"] == a.instance and lease["expires"] > time.time(), "stale lease")
    inventory(p)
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


def main():
    os.umask(0o077)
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
    try:
        print(json.dumps(work(cli.parse_args())))
    except RuntimeError as e:
        print(json.dumps(dict(error=str(e))))
        return 1
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as e:
        print(json.dumps(dict(error=type(e).__name__)))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
