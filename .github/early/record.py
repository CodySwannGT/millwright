#!/usr/bin/env python3
"""Digest records for the early build lane. Standard library only.

  record.py toolchain PLATFORM [key=value ...]   toolchain facts as JSON
  record.py digest PACKAGE PLATFORM TOOLCHAIN.json [key=value ...]
                                                  one platform's digest record
  record.py assemble OUT.json                     the run's single record, from
                                                  EARLY_* environment variables

A record holds digests only: the package sha256 and the path, mode, size and
sha256 of every member, never the package itself. Nothing here signs.
"""

import base64
import gzip
import hashlib
import json
import os
import platform
import re
import struct
import subprocess
import sys
import tarfile
import time
import zlib

RUSTC_PATH = re.compile(rb"/rustc/([0-9a-f]{40})/")


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sh(*argv, lines=None):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:  # a missing tool is a fact worth recording
        return f"unavailable: {e}"
    text = (r.stdout + r.stderr).strip()
    if lines:
        text = "\n".join(text.splitlines()[:lines])
    return text[:2000]


def toolchain(name, extra):
    info = dict(
        platform=platform.platform(),
        machine=platform.machine(),
        python=sys.version,
        zlib=[zlib.ZLIB_VERSION, getattr(zlib, "ZLIB_RUNTIME_VERSION", None)],
        rustc=sh("rustc", "-vV"),
        cargo=sh("cargo", "-V"),
        cc=sh("cc", "--version", lines=2),
    )
    if name == "mac":
        info.update(
            sw_vers=sh("sw_vers"),
            xcode=sh("xcodebuild", "-version"),
            developer_dir=sh("xcode-select", "-p"),
            sdk=sh("xcrun", "--sdk", "macosx", "--show-sdk-version"),
            ld=sh("ld", "-v", lines=3),
        )
    else:
        info.update(os_release=sh("head", "-4", "/etc/os-release"), ld=sh("ld", "--version", lines=1))
    commit = re.search(r"^commit-hash: ([0-9a-f]{40})$", info["rustc"], re.M)
    release = re.search(r"^release: (\S+)$", info["rustc"], re.M)
    info["rustc_commit"] = commit and commit.group(1)
    info["rustc_release"] = release and release.group(1)
    for item in extra:
        key, value = item.split("=", 1)
        info[key] = value
    return info


def macho_build(data):
    """LC_BUILD_VERSION and LC_UUID of a thin 64-bit Mach-O executable."""
    if data[:4] != b"\xcf\xfa\xed\xfe":
        return None
    ncmds = struct.unpack_from("<I", data, 16)[0]
    off, out = 32, {}

    def ver(v):
        return f"{v >> 16}.{(v >> 8) & 0xFF}.{v & 0xFF}"

    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<II", data, off)
        if cmd == 0x32:
            plat, minos, sdk, ntools = struct.unpack_from("<IIII", data, off + 8)
            tools = [struct.unpack_from("<II", data, off + 24 + 8 * i) for i in range(ntools)]
            out.update(platform=plat, minos=ver(minos), sdk=ver(sdk), tools={str(t): ver(v) for t, v in tools})
        elif cmd == 0x1B:
            out["uuid"] = data[off + 8 : off + 24].hex()
        off += size
    return out


def elf_comment(data):
    """The .comment section of a 64-bit little-endian ELF executable."""
    if data[:4] != b"\x7fELF" or data[4] != 2:
        return None
    shoff = struct.unpack_from("<Q", data, 0x28)[0]
    entsize, count, names = struct.unpack_from("<HHH", data, 0x3A)
    headers = [struct.unpack_from("<IIQQQQ", data, shoff + i * entsize) for i in range(count)]
    strtab = headers[names]
    for name, _, _, _, offset, size in headers:
        start = strtab[4] + name
        if data[start : data.index(b"\0", start)] == b".comment":
            return sorted({s.decode() for s in data[offset : offset + size].split(b"\0") if s})
    return []


def binary_facts(data):
    return dict(
        rustc_commits=sorted({m.decode() for m in RUSTC_PATH.findall(data)}),
        macho=macho_build(data),
        elf_comment=elf_comment(data),
    )


def digest(package, name, tool_path, extra):
    raw = open(package, "rb").read()
    members, files, binary = [], {}, None
    with tarfile.open(package, "r:gz") as tf:
        for m in tf:
            data = tf.extractfile(m).read() if m.isfile() else b""
            h = hashlib.sha256(data).hexdigest()
            members.append(dict(path=m.name, mode=oct(m.mode), size=m.size, sha256=h))
            files[m.name] = [h, bool(m.mode & 0o111)]
            if m.name == "bin/millwright":
                binary = binary_facts(data)
    out = dict(
        platform=name,
        status="built",
        built_at=now(),
        package_sha256=hashlib.sha256(raw).hexdigest(),
        package_size=len(raw),
        tar_sha256=hashlib.sha256(gzip.decompress(raw)).hexdigest(),
        member_count=len(members),
        # Same formula as the "files" field of release.py's manifest.
        files_manifest_hash=hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        members=members,
        binary=binary,
        toolchain=json.load(open(tool_path)),
    )
    for item in extra:
        key, value = item.split("=", 1)
        out[key] = value
    return out


def platform_result(name):
    """One platform's outcome from its job result and its gzip+base64 record."""
    result = os.environ.get(f"EARLY_{name.upper()}_RESULT", "")
    started = os.environ.get(f"EARLY_{name.upper()}_STARTED", "")
    encoded = os.environ.get(f"EARLY_{name.upper()}_RECORD", "")
    unavailable = os.environ.get(f"EARLY_{name.upper()}_UNAVAILABLE", "")
    reason = None
    if result == "success" and encoded and not unavailable:
        return json.loads(gzip.decompress(base64.b64decode(encoded)))
    if unavailable:
        status, reason = "unavailable", unavailable  # e.g. no network-denying sandbox
    elif result == "cancelled" and not started:
        status, reason = "unavailable", "no runner took the job"  # e.g. no hosted Mac capacity
    elif result == "skipped":
        status = "skipped"
    else:
        status = "failed"
    return dict(platform=name, status=status, reason=reason, job_result=result, job_started_at=started or None)


def assemble(out):
    env = os.environ
    platforms = {name: platform_result(name) for name in ("linux", "mac")}
    trees = {p.get("tree") for p in platforms.values() if p.get("status") == "built"}
    if len(trees) > 1:
        raise SystemExit(f"platforms built different trees: {sorted(trees)}")
    pr = env.get("EARLY_PR") or None
    record = dict(
        schema=1,
        kind="millwright-early-build-record",
        signed=False,
        installable=False,
        repository=env["GITHUB_REPOSITORY"],
        event=env["GITHUB_EVENT_NAME"],
        action=env.get("EARLY_ACTION") or None,
        pr=int(pr) if pr else None,
        pr_merged=env.get("EARLY_MERGED") == "true",
        run_id=int(env["GITHUB_RUN_ID"]),
        run_attempt=int(env["GITHUB_RUN_ATTEMPT"]),
        workflow_ref=env.get("GITHUB_WORKFLOW_REF"),
        workflow_sha=env.get("GITHUB_WORKFLOW_SHA"),
        event_sha=env["GITHUB_SHA"],
        base_sha=env.get("EARLY_BASE") or None,
        head_sha=env["EARLY_HEAD"],
        tree=trees.pop() if trees else None,
        recorded_at=now(),
        platforms=platforms,
    )
    with open(out, "w") as f:
        json.dump(record, f, indent=1, sort_keys=True)
        f.write("\n")
    for name, p in platforms.items():
        print(name, p["status"], p.get("package_sha256", ""), p.get("member_count", ""))


if __name__ == "__main__":
    command, args = sys.argv[1], sys.argv[2:]
    if command == "toolchain":
        json.dump(toolchain(args[0], args[1:]), sys.stdout, indent=1, sort_keys=True)
    elif command == "digest":
        json.dump(digest(args[0], args[1], args[2], args[3:]), sys.stdout, sort_keys=True)
    elif command == "assemble":
        assemble(args[0])
    else:
        raise SystemExit(__doc__)
