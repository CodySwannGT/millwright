"""Record engine/worker_io.receive outcomes and the trees it writes, for the Rust port's test.

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_worker_receive.py
"""
import base64
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "engine"))

import worker_io  # noqa: E402
from core import Error  # noqa: E402


def archive(members, fmt=tarfile.PAX_FORMAT):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=fmt) as t:
        for m in members:
            name, kind = m[0], m[1]
            info = tarfile.TarInfo(name)
            data = b""
            if kind == "file":
                data = m[2]
                info.size = len(data)
                info.mode = m[3] if len(m) > 3 else 0o644
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = m[2]
            elif kind == "link":
                info.type = tarfile.LNKTYPE
                info.linkname = m[2]
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
            t.addfile(info, io.BytesIO(data) if kind == "file" else None)
    return buf.getvalue()


def tree(base):
    out = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames.sort()
        rel = os.path.relpath(dirpath, base)
        if rel != ".":
            out.append([rel, "dir"])
        for f in sorted(filenames):
            p = os.path.join(dirpath, f)
            data = open(p, "rb").read()
            out.append([os.path.relpath(p, base), oct(os.stat(p).st_mode & 0o777),
                        hashlib.sha256(data).hexdigest()])
    return out


A = ("answer", "file", b'{"ok": true}')
cases = []


def case(label, payload, limit=1 << 20, source_limit=96 << 20, names=("src", "lib")):
    with tempfile.TemporaryDirectory() as d:
        paths = {n: os.path.join(d, n) for n in names}
        try:
            out = {"ok": base64.b64encode(worker_io.receive(payload, paths, limit, source_limit=source_limit)).decode()}
        except Error as e:
            out = {"error": e.code}
        except Exception as e:  # noqa: BLE001
            out = {"raised": type(e).__name__}
        cases.append({"label": label, "payload": base64.b64encode(payload).decode(), "limit": limit,
                      "source_limit": source_limit, "names": list(names), "expect": out, "tree": tree(d)})


f = lambda name, data=b"x", mode=0o644: (name, "file", data, mode)  # noqa: E731
case("plain", archive([A, ("work", "dir"), ("work/src", "dir"), f("work/src/a.txt", b"hello"),
                       f("work/src/bin/run.sh", b"#!/bin/sh\n", 0o750), f("work/lib/deep/x/y.py", b"pass")]))
case("no answer", archive([f("work/src/a.txt")]))
case("two answers", archive([A, A]))
case("answer dir", archive([("answer", "dir")]))
case("answer link", archive([("answer", "symlink", "x")]))
case("answer after files", archive([f("work/src/a.txt"), A]))
case("other root", archive([A, f("work/other/x")]))
case("outside", archive([A, f("x/y/z")]))
case("absolute", archive([A, f("/work/src/a")]))
case("dotdot", archive([A, f("work/src/../src/a")]))
case("dotdot first", archive([f("../answer"), A]))
case("env", archive([A, f("work/src/.env")]))
case("env sub", archive([A, f("work/src/conf/.env.local")]))
case("pem", archive([A, f("work/src/certs/k.pem")]))
case("git", archive([A, f("work/src/.git/config")]))
case("npmrc upper", archive([A, f("work/src/.NPMRC")]))
case("root file", archive([A, f("work/src")]))
case("work file", archive([A, f("work")]))
case("work dir only", archive([A, ("work", "dir")]))
case("symlink", archive([A, ("work/src/l", "symlink", "/etc/passwd")]))
case("hardlink", archive([A, f("work/src/a"), ("work/src/h", "link", "work/src/a")]))
case("fifo", archive([A, ("work/src/p", "fifo")]))
case("too big", archive([A, f("work/src/a", b"x" * 100)]), limit=99)
case("storage", archive([A, f("work/src/a", b"x" * 60), f("work/src/b", b"x" * 60)]), limit=100)
case("workspace", archive([A, f("work/src/a", b"x" * 60), f("work/src/b", b"x" * 60)]), source_limit=100)
case("duplicate", archive([A, f("work/src/a", b"1"), f("work/src/a", b"2")]))
case("file then dir", archive([A, f("work/src/a", b"1"), f("work/src/a/b", b"2")]))
case("garbage", b"not a tar archive at all" * 40)
case("empty", b"")
case("zeros", b"\0" * 1024)
case("truncated", archive([A, f("work/src/a", b"y" * 3000)])[:1500])
case("unicode", archive([A, f("work/src/é ü/naïve.txt", "ß".encode())]))
case("gnu long", archive([A, f("work/src/" + "d" * 120 + "/" + "n" * 120, b"long")], tarfile.GNU_FORMAT))
case("ustar", archive([A, f("work/lib/u.txt", b"u")], tarfile.USTAR_FORMAT))
case("dot parts", archive([A, f("work/./src/./a.txt", b"dot"), f("work//lib//b.txt", b"dbl")]))
case("trailing slash file", archive([A, f("work/src/c/", b"slash")]))
case("empty name", archive([("", "file", b"x", 0o644), A]))
case("exec bits", archive([A, f("work/src/x1", b"1", 0o100), f("work/src/x2", b"2", 0o001), f("work/src/x3", b"3", 0o4644)]))
case("answer big", archive([("answer", "file", b"a" * 5000, 0o644)]), limit=4000)
case("names missing", archive([A, f("work/src/a")]), names=("lib",))
case("pax path", archive([A, f("work/src/" + "p" * 200 + ".txt", b"pax")]))
case("dot answer", archive([f("./answer"), f("work/src/a")]))

out = Path(__file__).with_name("worker_receive.json")
out.write_text(json.dumps(cases, indent=0) + "\n")
print(len(cases), "cases", sum("ok" in c["expect"] for c in cases), "ok")
