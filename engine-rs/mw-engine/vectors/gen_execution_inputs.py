"""Record test vectors for delivery_inputs.py and execution_firecracker.py (issue #234).

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_execution_inputs.py
Synthetic inputs only. Git is a scripted stand-in that returns canned outputs in order and
records every call, so the Rust port must issue the same calls in the same order.
"""

import base64
import hashlib
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parents[2] / "engine"
sys.path.insert(0, str(ENGINE))

from core import Error, canonical, digest  # noqa: E402
import delivery_checks  # noqa: E402
import delivery_inputs  # noqa: E402
import execution_firecracker as fc  # noqa: E402


def outcome(fn, *args):
    try:
        return {"ok": fn(*args)}
    except Error as e:
        return {"error": e.code, "message": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


def write(name, value):
    rows = ",\n".join(json.dumps(v, ensure_ascii=False, separators=(",", ":")) for v in value)
    (HERE / f"{name}.json").write_text("[\n" + rows + "\n]\n")


def compact(data, limit=1 << 20):
    """Bytes for a vector: hex, or past `limit` bytes {"segments": [[hex, count], ...], "sha256"}
    where the longest stretch of one repeated unit (up to 64 bytes) is stored once with its count.
    Delivered files stay under delivery_checks' 8 MiB limit; the test checks the sha256."""
    if len(data) <= limit:
        return data.hex()
    mid, best = len(data) // 2, None

    def reach(fits):
        lo, hi = 0, 1
        while fits(hi):
            lo, hi = hi, hi * 2
        while hi - lo > 1:
            m = (lo + hi) // 2
            lo, hi = (m, hi) if fits(m) else (lo, m)
        return lo

    for p in range(1, 65):
        unit = data[mid:mid + p]
        right = reach(lambda k: mid + p * k <= len(data) and data[mid:mid + p * k] == unit * k)
        left = reach(lambda k: mid - p * k >= 0 and data[mid - p * k:mid] == unit * k)
        if best is None or p * (left + right) > best[0]:
            best = (p * (left + right), p, unit, mid - p * left)
    covered, p, unit, start = best
    end = start + covered
    segments = [[data[:start].hex(), 1], [unit.hex(), covered // p], [data[end:].hex(), 1]]
    return {"segments": [s for s in segments if s[0]], "sha256": hashlib.sha256(data).hexdigest()}


class Script:
    """git(root, *args, binary=False, data=None) answering from `replies` in order."""

    def __init__(self, replies):
        self.replies = [bytes.fromhex(r) for r in replies]
        self.calls = []

    def __call__(self, root, *args, binary=False, data=None):
        self.calls.append([str(root), [str(a) for a in args], None if data is None else data.hex()])
        if not self.replies:
            raise Error("git_failed", "no reply")
        out = self.replies.pop(0)
        return out if binary else out.decode().strip()


def tree(rows):
    """`git ls-tree -rzl` output for (mode, kind, oid, size, path) rows."""
    return b"".join(f"{m} {k} {o} {s:>7}\t{p}".encode() + b"\0" for m, k, o, s, p in rows).hex()


def blobs(rows):
    """`git cat-file --batch` output for (oid, data) rows."""
    return b"".join(o.encode() + b" blob " + str(len(d)).encode() + b"\n" + d + b"\n" for o, d in rows).hex()


def delivery_inputs_vectors():
    cases = []

    def limits(policy):
        cases.append({"fn": "limits", "args": [policy], "expect": outcome(lambda p: list(delivery_inputs.limits(p)), policy)})

    for policy in [{}, {"check_memory_mib": 6}, {"check_memory_mib": 5}, {"check_memory_mib": 3072},
                   {"check_memory_mib": 3073}, {"check_memory_mib": True}, {"check_memory_mib": 512.0},
                   {"check_memory_mib": "512"}, {"check_scratch_exec": 1}, {"check_scratch_exec": True},
                   {"check_scratch_exec": None}, {"check_scratch_mib": 600}, {"check_scratch_mib": 600, "check_memory_mib": 600},
                   {"check_scratch_mib": 0}, {"source_mib": 512}, {"source_mib": 513}, {"source_mib": 1},
                   {"source_mib": -1}, {"source_mib": 18446744073709551616}, {"check_memory_mib": 9223372036854775807},
                   [], "x", None, {"check_memory_mib": 5, "check_scratch_exec": 1}]:
        limits(policy)

    oid = "a" * 40
    oid2 = "b" * 40
    oid3 = "c" * 64
    base = {"mirrors": {"app": "/m/app", "lib": "/m/lib"}, "policy": {}}
    def exclusions(project):
        cases.append({"fn": "exclusions", "args": [project], "expect": outcome(delivery_inputs.exclusions, project)})
    for omitted in [{}, {"app/.env": oid}, {"app/config/.env.local": oid3}, {"app/id_rsa": oid}, {"app/x/server.PEM": oid},
                    {"app/.env": "A" * 40}, {"app/.env": oid[:39]}, {"app/.env": 5}, {"other/.env": oid},
                    {"app": oid}, {"app/": oid}, {"app/a/../.env": oid}, {"app/./.env": oid}, {"app/.git/.env": oid},
                    {"app//.env": oid}, {"app/readme.md": oid}, {"app/.env\n": oid}, {"app/key.key": oid},
                    {"app/.npmrc": oid, "lib/.netrc": oid2}, {"app/x.p12": oid + "d" * 24}, {"app/x.p12": oid + "d" * 23}]:
        exclusions(dict(base, policy={"omit_private": omitted}))
    exclusions(dict(base, policy={"omit_private": []}))
    exclusions(dict(base, policy={"omit_private": None}))
    exclusions({"mirrors": ["app"], "policy": {"omit_private": {"app/.env": oid}}})
    exclusions({"mirrors": "application", "policy": {"omit_private": {"app/.env": oid}}})
    exclusions({"mirrors": 5, "policy": {"omit_private": {"app/.env": oid}}})
    exclusions({"policy": {"omit_private": {"app/.env": oid}}})
    exclusions({"mirrors": {}})
    exclusions({"mirrors": {}, "policy": []})

    def scripted(fn, project, pins, replies, extra=()):
        git = Script(replies)
        if fn == "entries":
            call = lambda: [[str(r[0]), r[1], r[2], r[3].hex(), r[4]] for r in delivery_inputs.entries(project, pins, git)]
        elif fn == "source":
            include = None if not extra else set(extra[0])
            call = lambda: {k: [m, d.hex()] for k, (m, d) in delivery_inputs.source(project, pins, git, include=include).items()}
        elif fn == "checkout":
            branch, folders = extra
            call = lambda: delivery_inputs.checkout(project, pins, branch, {k: Path(v) for k, v in folders.items()}, git)
        else:
            root, names = extra
            call = lambda: {k: None if v is None else v.hex() for k, v in delivery_inputs.identities(root, pins, names, git).items()}
        result = outcome(call)
        cases.append({"fn": fn, "args": [project, pins, list(extra), replies], "expect": result, "calls": git.calls})

    one = {"mirrors": {"app": "/m/app"}, "policy": {}}
    two = {"mirrors": {"app": "/m/app", "lib": "/m/lib"}, "policy": {}}
    pins = {"app": "p1", "lib": "p2"}
    files = [("100644", "blob", oid, 3, "a.txt"), ("100755", "blob", oid2, 5, "bin/run")]
    ok_tree = tree(files)
    lib_tree = tree([("100644", "blob", oid3, 4, "lib.py")])
    for fn in ("entries", "source"):
        scripted(fn, one, pins, [ok_tree] + ([blobs([(oid, b"abc"), (oid2, b"hello")])] if fn == "source" else []))
        scripted(fn, two, pins, [ok_tree, lib_tree] + ([blobs([(oid, b"abc"), (oid2, b"hello")]), blobs([(oid3, b"text")])] if fn == "source" else []))
        scripted(fn, one, pins, [tree([("120000", "blob", oid, 3, "link")])])
        scripted(fn, one, pins, [(b"160000 commit " + oid.encode() + b"       -\tsub\0").hex()])
        scripted(fn, one, pins, [b"100644 blob x 3 nopath\0".hex()])
        scripted(fn, one, pins, [b"100644 blob 3\tpath\0".hex()])
        scripted(fn, one, pins, [b"100644 blob x 3\t\xff\0".hex()])
        scripted(fn, one, pins, [""])
        scripted(fn, one, {}, [ok_tree])
        scripted(fn, dict(one, policy={"source_mib": 1}), pins, [tree([("100644", "blob", oid, 1 << 20, "big")])])
        scripted(fn, dict(one, policy={"source_mib": 1}), pins, [tree([("100644", "blob", oid, (1 << 20) - 1, "big")]),
                                                               blobs([(oid, b"")])])
        private = dict(one, policy={"omit_private": {"app/.env": oid}})
        scripted(fn, private, pins, [tree([("100644", "blob", oid, 3, ".env")] + files[1:])] + ([blobs([(oid2, b"hello")])] if fn == "source" else []))
        scripted(fn, private, pins, [tree([("100644", "blob", oid2, 3, ".env")])])
        scripted(fn, private, pins, [tree(files[1:])] + ([blobs([(oid2, b"hello")])] if fn == "source" else []))
        private2 = dict(two, policy={"omit_private": {"lib/.env": oid, "app/z/.env": oid2}})
        scripted(fn, private2, pins, [ok_tree, lib_tree] + ([blobs([(oid, b"abc"), (oid2, b"hello")]), blobs([(oid3, b"text")])] if fn == "source" else []))
        preserved = dict(one, preserved_assets={"app": {"data.jsonl": oid}})
        scripted(fn, preserved, pins, [tree([("100644", "blob", oid, 9, "data.jsonl")] + files[1:])] + ([blobs([(oid2, b"hello")])] if fn == "source" else []))
        scripted(fn, preserved, pins, [tree([("100755", "blob", oid, 9, "data.jsonl")])])
        scripted(fn, preserved, pins, [tree([("100644", "blob", oid2, 9, "data.jsonl")])])
        scripted(fn, preserved, pins, [tree(files[1:])] + ([blobs([(oid2, b"hello")])] if fn == "source" else []))
    # source: batching, include filters and malformed batch replies.
    scripted("source", one, pins, [ok_tree, blobs([(oid2, b"hello")])], [["app/bin/run"]])
    scripted("source", one, pins, [ok_tree], [[]])
    scripted("source", one, pins, [ok_tree, blobs([(oid, b"abc")])])
    scripted("source", one, pins, [ok_tree, blobs([(oid, b"abd"), (oid2, b"hello")]) + "00"])
    scripted("source", one, pins, [ok_tree, (oid.encode() + b" blob 3\nabcX" + oid2.encode() + b" blob 5\nhello\n").hex()])
    scripted("source", one, pins, [ok_tree, (oid2.encode() + b" blob 3\nabc\n" + oid2.encode() + b" blob 5\nhello\n").hex()])
    scripted("source", one, pins, [ok_tree, (oid.encode() + b" blob 3\nab").hex()])
    big = [("100644", "blob", f"{i:040x}", 6 << 20, f"f{i}") for i in range(3)]
    scripted("source", dict(one, policy={"source_mib": 100}), pins,
             [tree(big), blobs([(big[0][2], b"x" * (6 << 20)), (big[1][2], b"y" * (6 << 20))])[:200], ""])
    scripted("source", dict(two, policy={"source_mib": 100}), pins,
             [tree(big[:2]), tree(big[2:]), blobs([(big[0][2], b"")])])
    # checkout
    folders = {"app": "/w/app", "lib": "/w/lib"}
    scripted("checkout", two, pins, ["", ""], ["mw/t1", folders])
    scripted("checkout", dict(two, policy={"omit_private": {"app/.env": oid}}), pins,
             [tree([("100644", "blob", oid, 3, ".env")]), lib_tree, "", "", "", "", ""], ["mw/t1", folders])
    scripted("checkout", dict(two, policy={"omit_private": {"app/.env": oid}}), pins,
             [tree([("100644", "blob", oid2, 3, ".env")]), lib_tree], ["mw/t1", folders])
    scripted("checkout", dict(two, preserved_assets={"lib": {"data.jsonl": oid}}), pins,
             [ok_tree, tree([("100644", "blob", oid, 3, "data.jsonl")]), "", "", "", "", ""], ["mw/t2", {"lib": "/w/lib"}])
    scripted("checkout", two, {"app": "p1"}, ["", ""], ["mw/t1", folders])
    scripted("checkout", two, pins, [], ["mw/t1", folders])
    # identities
    names = ["a.txt", "bin/run", "bin/missing", "a.txt", "deep/x/y", "zz"]
    reply = b"100644 blob " + oid.encode() + b"\ta.txt\0100644 blob " + oid2.encode() + b"\tzz\0"
    scripted("identities", None, "p1", [reply.hex(), (b"100755 blob " + oid2.encode() + b"\tbin/run\0").hex(), ""], ["/m/app", names])
    scripted("identities", None, "p1", ["", "", ""], ["/m/app", names])
    scripted("identities", None, "p1", [(b"100644 blob x\tother\0").hex()], ["/m/app", names])
    scripted("identities", None, "p1", [(b"100644 blob x\ta.txt").hex()], ["/m/app", names])
    scripted("identities", None, "p1", [(b"100644 blob x\ta.txt\0100644 blob x\ta.txt\0").hex()], ["/m/app", names])
    scripted("identities", None, "p1", [(b"no tab\0").hex()], ["/m/app", names])
    many = [f"dir/{'n' * 200}{i:05d}" for i in range(300)]
    scripted("identities", None, "p1", ["", "", ""], ["/m/app", many])
    scripted("identities", None, "p1", [], ["/m/app", []])
    write("delivery_inputs", cases)


def firecracker_vectors():
    cases = []
    request = {"nonce": "n1", "artifact": "a" * 64, "argv": ["python3"], "cwd": ".", "stdin": "", "policy": {}}
    with_stdin = dict(request, stdin="aGk=")
    boot = "5d1f6c8c-0a51-4f63-8f0e-6a7a3d1b2c3d"
    daemon = "7b1e2a34-55cd-4e2f-9a10-0b1c2d3e4f50"

    def record(**changes):
        r = dict(request=digest(request), image=delivery_checks.PYTHON, rc=0, boot=boot, daemon=daemon,
                 output="ok\n", clean=True)
        r.update(changes)
        return {k: v for k, v in r.items() if v is not ...}

    def line(r, prefix=b"MW_GUEST "):
        data = r if isinstance(r, bytes) else canonical(r).encode()
        return prefix + base64.b64encode(data)

    def case(raw, req=request):
        def run():
            try:
                rc, out, rest = fc.decode(raw, req)
                return [rc, out, rest]
            except ValueError:
                raise ValueError from None
        cases.append({"fn": "decode", "args": [compact(raw), req], "expect": outcome(run)})

    ok = record()
    case(b"boot log\n" + line(ok) + b"\nshutdown\n")
    # Text json.loads decodes as UTF-16 or UTF-32, non-finite floats and integers beyond 64 bits.
    text = canonical(ok)
    for encoding in ("utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be"):
        case(line(text.encode(encoding)))
        case(line('{"rc": NaN}'.encode(encoding)))
        case(line(b"[1, 2]".decode().encode(encoding)))
    case(line(b"\xff\xfe{\x00"))
    case(line(b"\xff\xfe\x00\xd8{\x00}\x00"))
    case(line(b"\x00\x00\xfe\xff\x00\x11\x00\x00"))
    case(line(b"{\x00\x00"))
    case(line(b"{}\x00"))
    case(line(b"\x00{"))
    case(line(b'{"rc": 1e400}'))
    case(line(b'{"rc": -1e400, "output": "x"}'))
    case(line(b'{"output": "NaN", "rc": 1}'))
    case(line(b'[NaN]'))
    case(line(b'-Infinity'))
    case(line(canonical(record(rc=2**70)).encode()))
    case(line(canonical(record(rc=2**70, output="NaN 1e400")).encode()))
    case(line(b'{"rc": 1e400, "x": "\\" NaN"}'))
    case(line(ok))
    case(b"x\r" + line(ok) + b"\r\n")
    case(line(ok) + b"\n" + line(ok))
    case(b"noise MW_GUEST \n" + line(ok))
    case(b"no record\n")
    case(line(ok)[:-1] + b"\n")
    case(line(ok) + b" ")
    case(b"MW_GUEST " + base64.b64encode(canonical(ok).encode())[:-4] + b"\n")
    case(b"MW_GUEST =QQ=\n")
    case(b"MW_GUEST QQ\n")
    case(line(b"not json"))
    case(line(b"[1,2]"))
    case(line(json.dumps(ok).encode()))
    case(line(canonical(ok).encode() + b" "))
    case(line(b'{"a":NaN}'))
    case(line(b'{"a":123456789012345678901234567890}'))
    case(line(b"\xff\xfe"))
    for change in [dict(rc=255), dict(rc=256), dict(rc=-1), dict(rc=1.0), dict(rc=True), dict(rc="0"),
                   dict(clean=1), dict(clean=False), dict(image="other"), dict(request="x"), dict(output=5),
                   dict(output="é" * 10), dict(output="x" * (1 << 20)), dict(output="é" * ((1 << 19) + 1)),
                   dict(extra=1), dict(clean=...), dict(boot=daemon), dict(boot=boot.upper()),
                   dict(boot="{" + boot + "}"), dict(boot=boot.replace("-", "")), dict(boot="urn:uuid:" + boot),
                   dict(boot="not-a-uuid"), dict(boot=5), dict(daemon=None),
                   dict(boot="5d1f6c8c-0a51-1f63-8f0e-6a7a3d1b2c3d"), dict(boot="5d1f6c8c-0a51-4f63-0f0e-6a7a3d1b2c3d"),
                   dict(boot="0x" + "1" * 30), dict(boot=" " + "1" * 31), dict(boot="-" + "1" * 32 + "-"),
                   dict(boot="+" + "1" * 31), dict(boot="1_" + "1" * 30), dict(boot="zz" + "1" * 30),
                   dict(stderr={"bytes": 3, "sha256": "f" * 64})]:
        case(line(record(**change)))
    for meta in [{"bytes": 3, "sha256": "f" * 64}, {"bytes": 0, "sha256": "f" * 64}, {"bytes": 1 << 20, "sha256": "f" * 64},
                 {"bytes": (1 << 20) + 1, "sha256": "f" * 64}, {"bytes": True, "sha256": "f" * 64},
                 {"bytes": 3, "sha256": "F" * 64}, {"bytes": 3}, {"bytes": 3, "sha256": "f" * 64, "x": 1}, [], "x"]:
        r = dict(record(), request=digest(with_stdin), stderr=meta)
        case(line(r), with_stdin)
    for data in [b"", b"a", b"ab", b"abc", bytes(range(256))]:
        cases.append({"fn": "b64encode", "args": [data.hex()], "expect": {"ok": base64.b64encode(data).decode()}})

    with tempfile.TemporaryDirectory() as tmp:
        kit = Path(tmp)
        fc.KIT = kit
        for initrd, entry in [(b"", b"#!/bin/sh\n"), (b"\x01\x02\x03", b"echo hi\n" * 50), (b"x" * 511, b""),
                              (b"y" * 1024, b"z" * 3)]:
            (kit / "initrd").write_bytes(initrd)
            original = fc.ROOT
            try:
                fake = kit / "root"
                fake.mkdir(exist_ok=True)
                (fake / "execution_boot.sh").write_bytes(entry)
                fc.ROOT = fake
                built = bytes(fc.boot())
            finally:
                fc.ROOT = original
            cases.append({"fn": "initramfs", "args": [initrd.hex(), entry.hex()],
                          "expect": {"ok": hashlib.sha256(built).hexdigest()}})
    write("execution_firecracker", cases)


delivery_inputs_vectors()
firecracker_vectors()
