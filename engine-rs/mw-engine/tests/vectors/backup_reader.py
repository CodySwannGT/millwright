"""Vectors for engine/backup_reader.py: Python-built gzip and zstd tar archives, valid, malformed
and fuzzed, read through `contents` the way `ops.restore` reads them.
Run: python3 -I -B engine-rs/mw-engine/tests/vectors/backup_reader.py"""

import gzip
import hashlib
import io
import json
import pathlib
import random
import shutil
import sys
import tarfile
import tempfile
import zlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from common import outcome  # noqa: E402

import backup_reader  # noqa: E402
from compression import zstd  # noqa: E402

rng = random.Random(1234)


def consume(path, every):
    """Iterate like ops.restore; `every` extracts every member, not just regular files."""
    log = []
    with backup_reader.contents(path) as tf:
        for ent in tf:
            row = [ent.name.encode("utf-8", "surrogateescape").hex(), ent.type.hex(), ent.size, ent.mode,
                   ent.linkname.encode("utf-8", "surrogateescape").hex(), ent.isfile(), ent.issparse()]
            if every or (ent.isfile() and not ent.issparse()):
                f = tf.extractfile(ent)
                if f is None:
                    row.append(None)
                else:
                    out = io.BytesIO()
                    shutil.copyfileobj(f, out)
                    row.append(hashlib.sha256(out.getvalue()).hexdigest())
            log.append(row)
    return log


def gz(data):
    return gzip.compress(data, mtime=0)


def zst(data, checksum=True):
    return zstd.compress(data, options={zstd.CompressionParameter.checksum_flag: int(checksum)})


def tar(members, fmt=tarfile.GNU_FORMAT, **kwargs):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=fmt, **kwargs) as t:
        for info, data in members:
            info.mtime = 0
            t.addfile(info, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


def entry(name, data=b"", kind=tarfile.REGTYPE, mode=0o644, link=""):
    info = tarfile.TarInfo(name)
    info.type, info.mode, info.linkname = kind, mode, link
    if kind == tarfile.REGTYPE:
        info.size = len(data)
        return info, data
    return info, None


def header(name=b"f", size=0, kind=b"0", mode=b"0000644\0", link=b"", magic=b"ustar  \0", raw_size=None,
           extra=b""):
    """One raw header block; the checksum is computed unless the caller damages it later."""
    h = bytearray(512)
    h[0:len(name)] = name
    h[100:108] = mode
    h[108:116] = b"0000000\0"
    h[116:124] = b"0000000\0"
    h[124:136] = raw_size if raw_size is not None else b"%011o\0" % size
    h[136:148] = b"00000000000\0"
    h[156:157] = kind
    h[157:157 + len(link)] = link
    h[257:265] = magic
    h[345:345 + len(extra)] = extra
    h[148:156] = b"        "
    h[148:156] = b"%06o\0 " % sum(h)
    return bytes(h)


def pad(data):
    return data + b"\0" * (-len(data) % 512)


def rec(key, value):
    """One pax record with its length computed."""
    body = b" " + key + b"=" + value + b"\n"
    n = len(body) + 1
    while len(str(n).encode()) + len(body) != n:
        n += 1
    return str(n).encode() + body


def pax(kind, *records):
    data = b"".join(rec(k, v) for k, v in records)
    return header(b"p", len(data), kind) + pad(data)


def end(data, blocks=2, record=True):
    data = data + b"\0" * 512 * blocks
    return data + b"\0" * (-len(data) % tarfile.RECORDSIZE) if record else data


big = bytes(i * 7 % 251 for i in range(300_000))
noise = bytes(rng.randrange(256) for _ in range(140_000))
files = [
    entry("state.db", b"sqlite" * 100),
    entry("restore.json", b'{"instance": "x"}'),
    entry("repos", kind=tarfile.DIRTYPE, mode=0o755),
    entry("repos/a.git/HEAD", b"ref: refs/heads/main\n", mode=0o755),
    entry("repos/empty", b""),
    entry("repos/link", kind=tarfile.SYMTYPE, link="HEAD"),
    entry("repos/hard", kind=tarfile.LNKTYPE, link="repos/empty"),
    entry("artifacts/" + "long-name-" * 20, b"long"),
    entry("artifacts/é ü", b"unicode"),
    entry("artifacts/big", big),
]
base = tar(files)
archives = [
    ("gnu gzip", gz(base), False),
    ("gnu zstd", zst(base), False),
    ("noise gzip", gz(tar([entry("n", noise)])), False),
    ("noise zstd", zst(tar([entry("n", noise)])), False),
    ("every member", gz(base), True),
    ("pax", gz(tar(files, tarfile.PAX_FORMAT, pax_headers={"comment": "x"})), False),
    ("pax zstd", zst(tar(files, tarfile.PAX_FORMAT)), False),
    ("ustar", gz(tar([entry("a", b"1"), entry("d/", kind=tarfile.DIRTYPE)], tarfile.USTAR_FORMAT)), True),
    ("zstd without checksum", zst(base, False), False),
    ("zstd two frames", zst(base) + zst(b""), False),
    ("zstd trailing", zst(base) + b"x", False),
    ("zstd truncated", zst(base)[:-1], False),
    ("zstd header only", zst(base)[:5], False),
    ("zstd magic only", zst(base)[:4], False),
    ("gzip two members", gz(base) + gz(b""), False),
    ("gzip trailing", gz(base) + b"\0", False),
    ("gzip truncated", gz(base)[:-4], False),
    ("gzip bad crc", gz(base)[:-8] + b"\0\0\0\0" + gz(base)[-4:], False),
    ("gzip bad size", gz(base)[:-4] + b"\0\0\0\0", False),
    ("gzip header only", gz(base)[:10], False),
    ("empty file", b"", False),
    ("not compressed", base, False),
    ("raw deflate", zlib.compress(base), False),
    ("empty tar", gz(end(b"")), False),
    ("no end blocks", gz(tar([entry("a", b"1")])[:1024]), False),
    ("one end block", gz(pad(header(b"a", 1)) + pad(b"1") + b"\0" * 512), False),
    ("end without record", gz(end(pad(header(b"a", 1)) + pad(b"1"), record=False)), False),
    ("extra record", gz(end(pad(header(b"a", 1)) + pad(b"1")) + b"\0" * tarfile.RECORDSIZE), False),
    ("data after end", gz(end(pad(header(b"a", 1)) + pad(b"1")) + b"x"), False),
    ("data inside end", gz(pad(header(b"a", 1)) + pad(b"1") + b"\0" * 1024 + b"x" + b"\0" * 511), False),
    ("odd tail", gz(end(pad(header(b"a", 1)) + pad(b"1")) + b"\0" * 100), False),
    ("truncated data", gz(header(b"a", 1000) + b"x" * 10), False),
    ("truncated data every", gz(header(b"a", 1000) + b"x" * 10), True),
    ("bad checksum", gz(end(header(b"a")[:148] + b"0000000\0" + header(b"a")[156:])), False),
    ("bad checksum later", gz(end(pad(header(b"a")) + header(b"b")[:148] + b"0000000\0" + header(b"b")[156:])),
     False),
    ("base256 size", gz(end(pad(header(b"a", raw_size=b"\x80" + b"\0" * 10 + b"\x03")) + pad(b"xyz"))), False),
    ("negative base256", gz(end(pad(header(b"a", raw_size=b"\xff" * 12)))), False),
    ("spaces size", gz(end(pad(header(b"a", raw_size=b"  3 \0       ")) + pad(b"xyz"))), False),
    ("bad size", gz(end(pad(header(b"a", raw_size=b"12x\0        ")))), False),
    ("empty size", gz(end(pad(header(b"a", raw_size=b"\0" * 12)))), False),
    ("gnu longname", gz(end(header(b"././@LongLink", 6, b"L") + pad(b"named\0") + header(b"x", 1) + pad(b"1"))),
     False),
    ("gnu longlink", gz(end(header(b"././@LongLink", 5, b"K") + pad(b"tgt\0\0") + header(b"x", 0, b"2"))), True),
    ("gnu longname truncated", gz(header(b"././@LongLink", 600, b"L") + b"n" * 100), False),
    ("pax bad record", gz(end(header(b"p", 8, b"x") + pad(b"9 a=b\n\n\n") + header(b"x"))), False),
    ("pax size", gz(end(header(b"p", 11, b"x") + pad(b"11 size=3\n\n"[:11]) + header(b"x", 9) + pad(b"abc"))),
     False),
    ("pax path", gz(end(pax(b"x", (b"path", b"/abs/p"), (b"linkpath", b"t")) + pad(header(b"x")))), False),
    ("pax binary", gz(end(pax(b"x", (b"hdrcharset", b"BINARY"), (b"path", b"\xff")) + pad(header(b"x")))), False),
    ("pax bad utf8", gz(end(pax(b"x", (b"path", b"\xff\xfe")) + pad(header(b"x")))), False),
    ("pax global", gz(end(pax(b"g", (b"comment", b"")) + header(b"x", 1) + pad(b"1"))), False),
    ("pax global path", gz(end(pax(b"g", (b"path", b"g")) + header(b"x", 1) + pad(b"1") + header(b"y"))), False),
    ("pax mtime uid", gz(end(pax(b"x", (b"mtime", b"1.5"), (b"uid", b"7"), (b"size", b"2"))
                             + header(b"x") + pad(b"ab"))), False),
    ("pax bad size", gz(end(pax(b"x", (b"size", b"x")) + header(b"x"))), False),
    ("pax big size", gz(end(pax(b"x", (b"size", b"99999999999999999999")) + header(b"x"))), False),
    ("pax underscore size", gz(end(pax(b"x", (b"size", b"1_0")) + header(b"x") + pad(b"a" * 10))), False),
    ("pax keyword equals", gz(end(header(b"p", 9, b"x") + pad(b"9 =a=b\n\n") + header(b"x"))), False),
    ("pax twice", gz(end(pax(b"x", (b"path", b"a")) + pax(b"x", (b"path", b"b")) + header(b"x"))), False),
    ("pax sparse 1.0", gz(end(pax(b"x", (b"GNU.sparse.major", b"1"), (b"GNU.sparse.minor", b"0"),
                                    (b"GNU.sparse.name", b"s"), (b"GNU.sparse.realsize", b"3"))
                               + header(b"x", 512) + pad(b"1\n0\n3\n") + pad(b"abc"))), False),
    ("pax sparse 0.1", gz(end(pax(b"x", (b"GNU.sparse.numblocks", b"1"), (b"GNU.sparse.map", b"0,3"),
                                    (b"GNU.sparse.size", b"3"), (b"GNU.sparse.name", b"t"))
                               + header(b"x", 3) + pad(b"abc"))), False),
    ("pax sparse 0.0", gz(end(pax(b"x", (b"GNU.sparse.size", b"3"), (b"GNU.sparse.numblocks", b"1"),
                                    (b"GNU.sparse.offset", b"0"), (b"GNU.sparse.numbytes", b"3"))
                               + header(b"x", 3) + pad(b"abc"))), False),
    ("pax zero length", gz(end(header(b"p", 4, b"x") + pad(b"0 a\n") + header(b"x"))), False),
    ("pax then end", gz(end(header(b"p", 13, b"x") + pad(b"13 comment=\n"))), False),
    ("pax gnu sparse 1.0", gz(end(header(b"p", 64, b"x") + pad(
        b"22 GNU.sparse.major=1\n22 GNU.sparse.minor=0\n20 GNU.sparse.name=s\n"[:64])
        + header(b"x", 512) + pad(b"1\n0\n3\n") + pad(b"abc"))), False),
    ("old gnu sparse", gz(end(header(b"s", 3, b"S", extra=b"%011o\0%011o\0" % (0, 3)) + pad(b"abc"))), False),
    ("old gnu sparse every", gz(end(header(b"s", 3, b"S", extra=b"%011o\0%011o\0" % (0, 3)) + pad(b"abc"))), True),
    ("dir slash", gz(end(header(b"d/", 0, b"\0"))), True),
    ("fifo", gz(end(header(b"f", 0, b"6"))), True),
    ("unknown type", gz(end(header(b"u", 3, b"Z") + pad(b"abc"))), True),
    ("v7 header", gz(end(header(b"v", 1, magic=b"\0" * 8) + pad(b"1"))), False),
    ("posix magic", gz(end(header(b"v", 1, magic=b"ustar\x0000") + pad(b"1"))), False),
    ("contiguous", gz(end(header(b"c", 2, b"7") + pad(b"ab"))), False),
    ("headers only", gz(header(b"a") * 3), False),
    ("not tar", gz(b"x" * 600), False),
    ("short tar", gz(b"x" * 100), False),
]

# Fuzz: damage the tar inside gzip (mostly headers), and the compressed streams themselves.
small = tar([entry("restore.json", b"{}"), entry("repos/a", b"a" * 700), entry("d", kind=tarfile.DIRTYPE),
             entry("x" * 120, b"long"), entry("l", kind=tarfile.SYMTYPE, link="a")])
small_pax = tar([entry("p" * 120, b"p"), entry("q", b"q" * 600)], tarfile.PAX_FORMAT)
for n in range(240):
    data = bytearray(small if n % 2 else small_pax)
    for _ in range(rng.randint(1, 4)):
        if rng.random() < 0.8:
            block = rng.choice([i for i in range(0, len(data), 512) if any(data[i:i + 512])])
            pos = block + rng.randrange(512)
        else:
            pos = rng.randrange(len(data))
        data[pos] = rng.choice([0, 0x20, 0x30 + rng.randrange(10), 0x80, 0xff, rng.randrange(256)])
    if n % 7 == 0:
        data = data[:rng.randrange(len(data))]
    archives.append((f"tar fuzz {n}", gz(bytes(data)), n % 3 == 0))
for n in range(60):
    stream = bytearray(gz(small) if n % 2 else zst(small))
    pos = rng.randrange(len(stream))
    stream[pos] ^= 1 << rng.randrange(8)
    archives.append((f"stream fuzz {n}", bytes(stream), False))

out = []
with tempfile.TemporaryDirectory(prefix="mw-reader-") as tmp:
    path = pathlib.Path(tmp) / "backup.tgz"
    for name, data, every in archives:
        path.write_bytes(data)
        result = outcome(lambda: consume(path, every))
        if every and any(row[6] for row in result.get("ok", [])):
            # Restore refuses sparse members before extracting; Rust leaves extracting one to Python.
            result = {"fallback": "sparse member extraction"}
        out.append([name, data.hex(), every, result])

target = pathlib.Path(__file__).with_name("backup_reader.json")
target.write_text(json.dumps(dict(clock=0, archives=out)) + "\n")
counts = {}
for row in out:
    key = next(iter(row[3]))
    counts[key] = counts.get(key, 0) + 1
print(f"{target.name}: {len(out)} archives {counts}")
