"""Record how Python 3.14's tarfile reads release artifacts, for economy_report's Rust reader.

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/economy_report_tar.py
Writes economy_report_tar.json next to this file: each case is an archive (hex), the member path
measure() looks for, Python's outcome of measure's reading steps, and whether the Rust reader
leaves the archive to Python (compressed archives).
"""
import gzip
import hashlib
import io
import json
import os
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = "app/index.html"


def outcome(data, path):
    try:
        with tarfile.open(fileobj=io.BytesIO(data)) as f:
            member = next((x for x in f if x.name == path and x.isfile()), None)
            if not (member and member.size <= 2**20):
                return {"error": "unavailable_surface"}
            html = f.extractfile(member).read().decode()
        return {"ok": hashlib.sha256(html.encode()).hexdigest()}
    except Exception as e:
        return {"raised": type(e).__name__}


def build(members, fmt=tarfile.USTAR_FORMAT):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=fmt) as t:
        for name, kind, data in members:
            info = tarfile.TarInfo(name)
            info.type = kind
            if kind == tarfile.SYMTYPE:
                info.linkname = "x"
            info.size = len(data) if data is not None else 0
            t.addfile(info, io.BytesIO(data) if data else None)
    return out.getvalue()


def checksum(block):
    block = bytearray(block)
    block[148:156] = b" " * 8
    s = sum(block)
    block[148:156] = b"%06o\0 " % s
    return bytes(block)


def patch(data, at, value, fix=True):
    data = bytearray(data)
    start = at - at % 512
    data[at:at + len(value)] = value
    if fix:
        data[start:start + 512] = checksum(data[start:start + 512])
    return bytes(data)


page = b"<html><body><button class=sign-in>Go</button></body></html>"
plain = build([("README", tarfile.REGTYPE, b"hello"), (PATH, tarfile.REGTYPE, page)])
cases = []


def case(name, data, path=PATH, python_only=False):
    cases.append(dict(name=name, tar=data.hex(), path=path, expect=outcome(data, path), python_only=python_only))


case("plain", plain)
case("missing", plain, "app/other.html")
case("first member", build([(PATH, tarfile.REGTYPE, page)]))
case("empty member", build([(PATH, tarfile.REGTYPE, b"")]))
case("directory of that name", build([(PATH, tarfile.DIRTYPE, None)]))
case("symlink of that name", build([(PATH, tarfile.SYMTYPE, None)]))
case("later duplicate", build([(PATH, tarfile.REGTYPE, b"one"), (PATH, tarfile.REGTYPE, b"two")]))
case("not utf-8", build([(PATH, tarfile.REGTYPE, b"\xff\xfe")]))
case("surrogate utf-8", build([(PATH, tarfile.REGTYPE, b"\xed\xa0\x80")]))
case("empty data", b"")
case("short header", plain[:100])
case("zeros", b"\0" * 1024)
case("only end", b"\0" * 512 + plain)
case("bad checksum first", patch(plain, 148, b"0000000\0", fix=False))
case("bad checksum second", patch(plain, 1024 + 148, b"0000000\0", fix=False))
case("invalid size first", patch(plain, 124, b"0000000009\0\0"))
case("invalid size second", patch(plain, 1024 + 124, b"00000000x9\0\0"))
case("spaces in size", patch(plain, 1024 + 124, b"   73      \0"))
case("empty size field", patch(plain, 512 * 2 + 124, b"\0" * 12))
case("signed checksum", patch(build([("\u00e9t\u00e9", tarfile.REGTYPE, b"x"), (PATH, tarfile.REGTYPE, page)]), 0, b""))
case("prefix name", patch(build([("index.html", tarfile.REGTYPE, page)]), 345, b"app\0"))
case("prefix and trailing slash dir", patch(build([("index.html/", tarfile.DIRTYPE, None)]), 345, b"app\0"))
case("v7 directory", patch(build([(PATH + "/", tarfile.REGTYPE, b"")]), 156, b"\0"))
case("truncated target data", plain[:1024 + 512 + 10])
case("truncated earlier data", build([("big", tarfile.REGTYPE, b"x" * 2000), (PATH, tarfile.REGTYPE, page)])[:700])
case("earlier data ends at block", build([("big", tarfile.REGTYPE, b"x" * 512)])[:1024])
case("unknown type skips data", patch(build([("odd", tarfile.REGTYPE, b"<p>" * 300), (PATH, tarfile.REGTYPE, page)]), 156, b"Z"))
case("symlink with size keeps data", patch(build([("ln", tarfile.SYMTYPE, None), (PATH, tarfile.REGTYPE, page)]), 124, b"00000001000\0"))
case("contiguous type", patch(build([(PATH, tarfile.REGTYPE, page)]), 156, b"7"))
case("too large", patch(build([(PATH, tarfile.REGTYPE, b"")]), 124, b"04000001000\0"))
case("non-ascii in mode", patch(plain, 100, b"\xc3\xa9\0"))
case("garbage after member", plain[:1024 + 512 + 512] + b"junk" * 128)
case("pax header", build([("a" * 120 + ".html", tarfile.REGTYPE, page)], tarfile.PAX_FORMAT), "a" * 120 + ".html")
case("gnu longname", build([("b" * 120, tarfile.REGTYPE, page)], tarfile.GNU_FORMAT), "b" * 120)
case("pax before target", build([("c" * 120, tarfile.REGTYPE, b"x"), (PATH, tarfile.REGTYPE, page)], tarfile.PAX_FORMAT))
case("pax non-ascii target", build([("app/\u00e9.html", tarfile.REGTYPE, page)], tarfile.PAX_FORMAT), "app/\u00e9.html")
case("pax truncated target", build([("d" * 120, tarfile.REGTYPE, page)], tarfile.PAX_FORMAT)[:1536 + 10], "d" * 120)
case("gzip", gzip.compress(plain, mtime=0), PATH, True)
case("base-256 size", patch(plain, 124, b"\x80" + b"\0" * 10 + b"\x05"))
case("plus sign size", patch(plain, 1024 + 124, b"+0000000073\0"))

json.dump(cases, open(os.path.join(HERE, "economy_report_tar.json"), "w"), indent=0)
print(len(cases))
