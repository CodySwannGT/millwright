"""Record Python's tarfile read path and worker_io outcomes for the Rust port (issue #234).

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_worker_io.py
Synthetic archives only (made here with tarfile and then damaged on purpose). Archives are stored
zlib-compressed and base64-encoded. Writes vectors/tarfile.json and vectors/worker_io.json.
"""

import base64
import hashlib
import io
import json
import os
import random
import sys
import tarfile
import tempfile
import time
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "engine"))

import worker_io  # noqa: E402
from core import Error  # noqa: E402


def pack(data):
    return base64.b64encode(zlib.compress(data, 9)).decode()


def walk(data):
    """Iterate as worker_io.receive does: every member, reading the data of small regular files."""
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            out = []
            for m in archive:
                rec = [m.name.encode("utf-8", "surrogateescape").hex(), str(m.size), m.type.hex(), str(m.mode),
                       m.issparse(), m.isfile(), m.isdir()]
                if m.isfile() and not m.issparse() and 0 <= m.size < 1 << 20:
                    try:
                        rec.append(hashlib.sha256(archive.extractfile(m).read()).hexdigest())
                    except tarfile.TarError:
                        rec.append("readerror")
                out.append(rec)
                if len(out) > 400:
                    break
            return {"ok": out}
    except (tarfile.TarError, ValueError):
        return {"error": "tar"}
    except RecursionError:
        return {"error": "recursion"}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


def chksum(block):
    block = bytearray(block)
    block[148:156] = b" " * 8
    s = sum(block)
    block[148:156] = b"%06o\0 " % s
    return bytes(block)


def build(rng, fmt):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=fmt) as t:
        def add(name, data=b"", kind=tarfile.REGTYPE, mode=0o644, **k):
            info = tarfile.TarInfo(name)
            info.type = kind
            info.mode = mode
            info.size = len(data) if kind in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.CONTTYPE) else 0
            for key, v in k.items():
                setattr(info, key, v)
            t.addfile(info, io.BytesIO(data) if info.size else None)
        add("answer", b'{"ok":true}')
        add("work", kind=tarfile.DIRTYPE, mode=0o755)
        for _ in range(rng.randint(0, 5)):
            depth = rng.randint(1, 4)
            name = "/".join(rng.choice(["work", "app", "src", "a" * rng.randint(1, 120), "b.py", "..", ".",
                                        "", "x\udcff", "é", "dir/"]) for _ in range(depth))
            kind = rng.choice([tarfile.REGTYPE, tarfile.REGTYPE, tarfile.DIRTYPE, tarfile.SYMTYPE,
                               tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CONTTYPE, tarfile.AREGTYPE])
            data = rng.randbytes(rng.choice([0, 1, 511, 512, 513, 2000]))
            extra = {}
            if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                extra["linkname"] = rng.choice(["target", "l" * 150])
            if fmt == tarfile.PAX_FORMAT and rng.random() < 0.3:
                extra["pax_headers"] = {"comment": "c", "mtime": "1.5"}
            try:
                add(name, data, kind, rng.choice([0o644, 0o755, 0o700, 0o4111]), **extra)
            except (ValueError, UnicodeEncodeError):
                pass
    return buf.getvalue()


def mutate(rng, data):
    data = bytearray(data)
    choice = rng.randrange(9)
    blocks = max(1, len(data) // 512)
    b = rng.randrange(blocks) * 512
    if choice == 0 and len(data) > 1:
        del data[rng.randrange(1, len(data)):]
    elif choice == 1:
        for _ in range(rng.randint(1, 4)):
            data[rng.randrange(len(data))] = rng.randrange(256)
    elif choice in (2, 3, 4) and len(data) >= b + 512:
        # Change one header field and fix its checksum, so the header is read.
        block = bytearray(data[b:b + 512])
        field = rng.choice([(0, 100), (100, 108), (124, 136), (156, 157), (345, 500), (482, 483),
                            (483, 495), (386, 410)])
        a, z = field
        values = [b"S", b"L", b"K", b"x", b"g", b"X", b"5", b"7", b"Z", b"\0", b"0",
                  b"\x80" + bytes(max(0, z - a - 2)) + b"\x10", b"\xff" * (z - a), b" 17 ", b"0o17", b"1_7", b"9",
                  b"-1", b"\x1c7", b"7\x00junk", b"\xc3\xa9", b"./answer", b"answer/", b"work/app/x"]
        v = rng.choice(values)[: z - a]
        block[a:a + len(v)] = v
        if a < 100 or a >= 345:
            pass
        data[b:b + 512] = chksum(bytes(block)) if choice != 4 else bytes(block)
    elif choice == 5:
        data += rng.randbytes(rng.choice([1, 100, 512]))
    elif choice == 6 and len(data) >= b + 512:
        data[b:b + 512] = bytes(512)
    elif choice == 7:
        data = data[:b] + data[b + 512:]
    else:
        data = data[: b] + data[b:]
    return bytes(data)


def header(name, kind, size=0, prefix=b"", mode=0o644, extra=None):
    block = bytearray(512)
    block[0:len(name)] = name
    block[100:108] = b"%07o\0" % mode
    block[108:124] = b"0000000\x000000000\x00"
    block[124:136] = b"%011o\0" % size if size >= 0 else b"\xff" * 12
    block[136:148] = b"00000000000\0"
    block[156:157] = kind
    block[257:265] = b"ustar\x0000"
    block[345:345 + len(prefix)] = prefix
    for pos, value in (extra or {}).items():
        block[pos:pos + len(value)] = value
    return chksum(bytes(block))


def body(data):
    return data + bytes(-len(data) % 512)


def pax(records, kind=b"x"):
    payload = b""
    for k, v in records:
        rec = b" " + k + b"=" + v + b"\n"
        n = len(rec) + 1
        while len(str(n).encode()) + len(rec) != n:
            n += 1
        payload += str(n).encode() + rec
    return header(b"././@PaxHeader", kind, len(payload)) + body(payload)


def crafted():
    ans = header(b"answer", b"0", 3) + body(b"yes")
    end = bytes(1024)
    f = header(b"work/app/f.py", b"0", 2, mode=0o755) + body(b"hi")
    cases = [
        b"", bytes(512), bytes(10), ans + end, ans, ans[:600], ans + bytes(100), f + ans + end,
        header(b"work", b"5", 0) + ans + end,
        header(b"work", b"5", 600) + ans + end,
        header(b"x" * 99, b"0", 0, prefix=b"work/app") + ans + end,
        header(b"././@LongLink", b"L", 20) + body(b"work/app/" + b"y" * 10 + b"\0") + f + ans + end,
        header(b"././@LongLink", b"L", 7) + body(b"answer\0") + header(b"zz", b"0", 3) + body(b"abc") + end,
        header(b"././@LongLink", b"L", 7) + body(b"answer\0") + bytes(512) + end,
        header(b"././@LongLink", b"K", 7) + body(b"target\0") + header(b"lnk", b"2", 0) + ans + end,
        header(b"././@LongLink", b"L", -1) + ans + end,
        pax([(b"path", b"answer")]) + header(b"zz", b"0", 3) + body(b"abc") + end,
        pax([(b"path", b"work/app/dir///")]) + header(b"zz", b"5", 0) + ans + end,
        pax([(b"size", b"5")]) + header(b"answer", b"0", 3) + body(b"abcde") + end,
        pax([(b"size", b"\xd9\xa5")]) + header(b"answer", b"0", 3) + body(b"abcde") + end,
        pax([(b"size", b"x")]) + header(b"answer", b"0", 3) + body(b"abc") + end,
        pax([(b"size", b"-5")]) + header(b"answer", b"0", 3) + body(b"abc") + end,
        pax([(b"size", b"1_0")]) + header(b"answer", b"0", 3) + body(b"abcdefghij") + end,
        pax([(b"size", b"9" * 5000)]) + header(b"answer", b"0", 3) + body(b"abc") + end,
        pax([(b"path", b"x\xff")]) + header(b"zz", b"0", 0) + ans + end,
        pax([(b"hdrcharset", b"BINARY"), (b"path", b"bin\xfe")]) + header(b"zz", b"0", 0) + ans + end,
        pax([(b"GNU.sparse.name", b"answer"), (b"GNU.sparse.map", b"0,3")]) + header(b"zz", b"0", 3)
        + body(b"abc") + end,
        pax([(b"GNU.sparse.map", b"0,x")]) + header(b"answer", b"0", 3) + body(b"abc") + end,
        pax([(b"GNU.sparse.size", b"3"), (b"GNU.sparse.offset", b"0"), (b"GNU.sparse.numbytes", b"3")])
        + header(b"answer", b"0", 3) + body(b"abc") + end,
        ans + pax([(b"GNU.sparse.size", b"3"), (b"GNU.sparse.offset", b"q")]) + header(b"z", b"0", 3)
        + body(b"abc") + end,
        pax([(b"GNU.sparse.size", b"3"), (b"GNU.sparse.offset", b"q")]) + ans + end,
        pax([(b"GNU.sparse.size", b"x")]) + ans + end,
        pax([(b"GNU.sparse.realsize", b"x")]) + ans + end,
        pax([(b"GNU.sparse.major", b"1"), (b"GNU.sparse.minor", b"0")]) + header(b"answer", b"0", 512)
        + body(b"1\n0\n3\n") + body(b"abc") + end,
        pax([(b"GNU.sparse.major", b"1"), (b"GNU.sparse.minor", b"0")]) + header(b"answer", b"0", 512)
        + body(b"x\n") + end,
        pax([(b"GNU.sparse.major", b"1"), (b"GNU.sparse.minor", b"0")]) + header(b"answer", b"0", 512)
        + body(b"nonewline") + end,
        pax([(b"mtime", b"abc"), (b"uid", b"x"), (b"comment", b"\xff")]) + ans + end,
        pax([(b"path", b"work")], b"g") + header(b"zz", b"5", 0) + header(b"yy", b"0", 3) + body(b"abc")
        + ans + end,
        pax([(b"path", b"answer")], b"X") + header(b"zz", b"0", 3) + body(b"abc") + end,
        header(b"././@PaxHeader", b"x", 11) + body(b"3 a=\n") + ans + end,
        header(b"././@PaxHeader", b"x", 11) + body(b"11 a=b\n") + ans + end,
        header(b"././@PaxHeader", b"x", 11) + body(b"10 =bcdef\n") + ans + end,
        header(b"././@PaxHeader", b"x", 11) + body(b"10 abcdefg\n") + ans + end,
        header(b"././@PaxHeader", b"x", 11) + body(b"10 abc=ef\x00") + ans + end,
        header(b"././@PaxHeader", b"x", 30) + body(b"123456789012345678901 a=b\n") + ans + end,
        header(b"././@PaxHeader", b"x", 11) + body(b"x0 abc=ef\n") + ans + end,
        header(b"././@PaxHeader", b"x", 11) + body(b"\x00garbage") + ans + end,
        ans + header(b"././@PaxHeader", b"x", 11) + body(b"10 abcdefg\n") + ans + end,
        ans + header(b"././@LongLink", b"L", 7) + body(b"answer\0") + bytes(512),
        ans + header(b"././@LongLink", b"L", 7) + body(b"answer\0") + b"junk",
        header(b"sp", b"S", 3, extra={483: b"00000000003\0"}) + body(b"abc") + ans + end,
        header(b"sp", b"S", 3, extra={482: b"\x01", 483: b"00000000003\0"}) + bytes(512) + body(b"abc") + ans
        + end,
        header(b"sp", b"S", 3, extra={482: b"\x01", 483: b"00000000003\0"}) + b"short",
        header(b"sp", b"S", 3, extra={482: b"\x01", 483: b"00000000003\0"}) + b"0" * 505,
        header(b"sp", b"S", 3, extra={386: b"zz"}) + ans + end,
        header(b"answer", b"S", 3, extra={483: b"00000000003\0"}) + body(b"abc") + end,
        header(b"answer", b"0", 3, extra={124: b"\x80" + bytes(10) + b"\x03"}) + body(b"abc") + end,
        header(b"answer", b"0", 3, extra={124: b"\xff" * 12}) + body(b"abc") + end,
        header(b"answer", b"0", 3, extra={100: b"\xff\xff\xff\xff\xff\xff\xff\xf0"}) + body(b"abc") + end,
        header(b"answer", b"Z", 3) + body(b"abc") + end,
        header(b"answer", b"1", 3) + ans + end,
        header(b"answer/", b"\0", 0) + ans + end,
        header(b"work/", b"\0", 0) + ans + end,
        header(b"//work/app/f", b"0", 1) + body(b"a") + ans + end,
        header(b"///work", b"5", 0) + ans + end,
        header(b"work/./app/../x", b"0", 1) + body(b"a") + ans + end,
        ans[:148] + b"0000000\0" + ans[156:] + end,
        header(b"answer", b"0", 3, extra={148: b"\x80\0\0\0\0\0\0\x01"}) + end,
    ]
    deep = b"".join(header(b"././@LongLink", b"L", 7) + body(b"answer\0") for _ in range(400)) + ans + end
    cases.append(deep)
    return cases


def ints(rng):
    out = []
    samples = ["0", "", " ", "7", "8", "17", " 17", "17 ", "\t17\n", "0o17", "0O17", "0o", "0o_7", "1_7",
               "1__7", "_17", "17_", "+5", "-5", "--5", "+", "\x1c7", "7\x1c", "\u2003" + "7", "٣", "٣٤",
               "0x1f", "1e3", "１２", "00", "0_0", "7\u00a0", "\x85" + "1", "1" * 4300, "1" * 4301, "9" * 50,
               "\x7f1", "1\x7f", "١_٢"]
    for s in samples:
        for base in (8, 10):
            try:
                v = int(s, base)
                v = v if -(1 << 126) < v < 1 << 126 else ("big" if v > 0 else "-big")
            except ValueError:
                v = None
            out.append({"s": s, "base": base, "expect": v})
    for s in [b"12", b" 12 ", b"1_2", b"\x1c12", b"12\x00", b"\xd9\xa3", b"-3", b"", b"0x1", b"1" * 4301]:
        try:
            v = int(s)
            v = v if -(1 << 126) < v < 1 << 126 else "big"
        except ValueError:
            v = None
        out.append({"bytes": s.hex(), "expect": v})
    return out


def exchanges():
    cases = []
    budget = {"expires": int(time.time()) + 3600, "remaining_seconds": 30}
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}

    def run(cmd, name, payload, budget=budget, source_limit=96 << 20, away=False):
        tmp = tempfile.mkdtemp()
        try:
            out = worker_io.exchange(cmd, name, env, tmp, payload, budget, source_limit=source_limit, away=away)
            expect = {"ok": [out[0].hex() if len(out[0]) < 4096 else hashlib.sha256(out[0]).hexdigest(),
                             out[1]]}
        except Error as e:
            expect = {"error": e.code, "message": str(e)}
        except Exception as e:  # noqa: BLE001
            expect = {"raised": type(e).__name__}
        finally:
            os.rmdir(tmp)
        fill = len(set(payload)) == 1 and len(payload) > 64
        shown = {"fill": payload[:1].hex(), "n": len(payload)} if fill else {"hex": payload.hex()}
        cases.append({"cmd": cmd, "name": name, "payload": shown, "budget": budget,
                      "source_limit": source_limit, **({"away": True} if away else {}), "expect": expect})

    sh = "/bin/sh"
    run([sh, "-c", "cat"], None, b"hello")
    run([sh, "-c", "cat"], None, b"x" * 100000)
    run([sh, "-c", "cat; echo err >&2"], None, b"")
    run([sh, "-c", "echo partial; exit 3"], None, b"")
    run([sh, "-c", "echo partial; exit 3"], "mw-test", b"")
    run([sh, "-c", "exit 4"], "mw-test", b"")
    run([sh, "-c", "echo out; echo 'Rate Limit hit' >&2; exit 1"], "mw-test", b"")
    run([sh, "-c", "echo 'Rate Limit hit' >&2; exit 1"], "mw-test", b"")
    run([sh, "-c", "echo out; echo 'QUOTA' >&2; exit 1"], None, b"")
    run([sh, "-c", "echo 'please LOGIN' >&2; exit 1"], None, b"")
    run([sh, "-c", "echo 'No space left on device' >&2; exit 1"], "mw-test", b"")
    run([sh, "-c", "echo 'disk quota exceeded' >&2; exit 1"], None, b"")
    run([sh, "-c", "head -c 20000 /dev/zero | tr '\\0' e >&2; echo quota >&2; exit 2"], None, b"")
    run([sh, "-c", "kill -9 $$"], None, b"")
    run([sh, "-c", "exec 0<&-; echo closed"], None, b"y" * 200000)
    run([sh, "-c", "echo $FOO; env | grep -v -e PWD -e SHLVL -e '^_=' | sort"], None, b"")
    run(["/nonexistent-mw-binary"], None, b"")
    run([sh, "-c", "true"], None, b"", budget={"remaining_seconds": 1})
    run([sh, "-c", "true"], None, b"", budget={"expires": 1, "remaining_seconds": 30})
    run([sh, "-c", "true"], None, b"", budget={"expires": int(time.time()) + 60, "remaining_seconds": -1})
    run([sh, "-c", "true"], None, b"", budget={"expires": int(time.time()) + 60, "remaining_seconds": "x"})
    run([sh, "-c", "true"], None, b"", budget={"expires": "x", "remaining_seconds": 5})
    run([sh, "-c", "sleep 5"], None, b"", budget={"expires": int(time.time()) + 60, "remaining_seconds": 0.3})
    run([sh, "-c", "head -c 5000000 /dev/zero"], None, b"")
    run([sh, "-c", "head -c 5000000 /dev/zero"], "", b"")
    # On another machine (`away`): stdin stays open, and the machine's own exits mean it is lost.
    run([sh, "-c", "head -c 2; echo"], None, b"hello", away=True)
    run([sh, "-c", "head -c 2; echo"], "mw-test", b"hello", away=True)
    run([sh, "-c", "echo busy >&2; exit 75"], None, b"", away=True)
    run([sh, "-c", "exit 255"], None, b"", away=True)
    # 301 bytes of stderr: the cut at 300 falls inside the last character.
    run([sh, "-c", "printf x >&2; for i in $(seq 150); do printf '\\303\\251' >&2; done; exit 255"], None, b"",
        away=True)
    run([sh, "-c", "kill -9 $$"], None, b"", away=True)
    run([sh, "-c", "echo out; echo quota >&2; exit 3"], "mw-test", b"", away=True)
    run([sh, "-c", "echo out; exit 3"], "mw-test", b"", away=True)
    run([sh, "-c", "exit 3"], None, b"", away=True)
    run([sh, "-c", "sleep 5"], "mw-test", b"", budget={"expires": int(time.time()) + 60, "remaining_seconds": 0.3},
        away=True)
    return cases


def main():
    rng = random.Random(23401)
    tars = []
    archives = crafted()
    for fmt in (tarfile.USTAR_FORMAT, tarfile.GNU_FORMAT, tarfile.PAX_FORMAT):
        for _ in range(25):
            base = build(rng, fmt)
            archives.append(base)
            for _ in range(5):
                archives.append(mutate(rng, base))
    for data in archives:
        # Keep vectors small: the final zero record padding adds nothing after two end blocks.
        tars.append({"tar": pack(data), "expect": walk(data)})
    (HERE / "tarfile.json").write_text(
        "[\n" + ",\n".join(json.dumps(c, separators=(",", ":")) for c in tars) + "\n]\n")
    vectors = {"ints": ints(rng), "exchange": exchanges()}
    (HERE / "worker_io.json").write_text(json.dumps(vectors, ensure_ascii=False, indent=0) + "\n")


main()
