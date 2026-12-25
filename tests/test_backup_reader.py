"""End-of-stream checks must precede any transfer of the writer authority."""
import gzip
import hashlib
import io
import json
import os
import random
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from helper import Factory, ROOT

sys.path.insert(0, str(ROOT / "engine"))
try:
    import backup_reader as reader
    from core import Error
finally:
    sys.path.pop(0)


# A checksummed single frame containing a standard tar with restore.json = b'{}'.
FRAME = bytes.fromhex(
    "28b52ffd04487d02002403726573746f72652e6a736f6e0030303030363434003000300030323000"
    "30313033313300203075737461720030307b7d00000a00f905f004cf110016c3116862a6bf18064a03a38141a6097c0198ae5a41"
)


class ArchiveReader(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "decoded"
        self.raw = io.BytesIO()
        with tarfile.open(fileobj=self.raw, mode="w") as tar:
            info = tarfile.TarInfo("restore.json")
            info.size = 2
            tar.addfile(info, io.BytesIO(b"{}"))
        self.data = self.raw.getvalue()

    def consume(self, payload):
        self.path.write_bytes(payload)
        with reader.contents(self.path) as tar:
            return [(m.name, tar.extractfile(m).read()) for m in tar]

    def reject(self, payload):
        with self.assertRaises(Error) as error:
            self.consume(payload)
        self.assertEqual(error.exception.code, "INVALID_BACKUP")

    def test_end_markers_include_parser_read_ahead(self):
        expected = [("restore.json", b"{}")]
        for length in [2048, 2560, len(self.data)]:
            self.assertEqual(self.consume(gzip.compress(self.data[:length])), expected)
        for data in [self.data[:1024], self.data[:1536], self.data[:2047], self.data + b"\0" * 16,
                     self.data + b"\0" * tarfile.RECORDSIZE, self.data + self.data, self.data[:2048] + b"x" * 512]:
            self.reject(gzip.compress(data))

    def test_late_trailer_damage_and_extra_members(self):
        data = gzip.compress(self.data)
        for changed in (data[:-1], data[:-1] + b"x", data + data, data + gzip.compress(b""), data + b"junk"):
            self.reject(changed)

    def test_compact_frame_or_explicit_unavailable(self):
        try:
            result = self.consume(FRAME)
        except Error as exc:
            self.assertEqual(exc.code, "ZSTD_REQUIRED")
            return
        self.assertEqual(result, [("restore.json", b"{}")])
        for changed in [FRAME[:-1], FRAME[:-1] + b"X", FRAME + FRAME, FRAME + b"\0",
                        FRAME[:5] + b"\x98" + FRAME[6:],
                        FRAME[:4] + bytes([FRAME[4] & ~4]) + FRAME[5:-4]]:
            self.reject(changed)

    def test_mixed_blocks_at_input_boundary(self):
        try:
            from compression import zstd
        except ImportError:
            # Exercise the portable implementation with a complete frame on older Python.
            try:
                self.assertEqual(b"".join(reader.library_frame(io.BytesIO(FRAME))), self.data)
            except Error as exc:
                self.assertEqual(exc.code, "ZSTD_REQUIRED")
            return
        for n in [reader.BLOCK - 1, reader.BLOCK, reader.BLOCK + 1, 2 * reader.BLOCK]:
            raw = bytes(8192) + random.Random(1).randbytes(n) + bytes(9216)
            encoded = zstd.compress(raw, level=1)
            self.assertEqual(b"".join(reader.compact(io.BytesIO(encoded))), raw)
            with self.assertRaises(Error):
                b"".join(reader.compact(io.BytesIO(encoded[:-1])))

    def test_exhausted_storage_and_missing_decoder(self):
        with patch.object(reader.shutil, "disk_usage", return_value=type("Space", (), {"free": 2000})):
            self.reject(gzip.compress(self.data))
        with patch.object(reader, "decoder", side_effect=Error("ZSTD_REQUIRED")), \
                patch.dict(sys.modules, {"compression": None}):
            with self.assertRaises(Error) as error:
                self.consume(FRAME)
            self.assertEqual(error.exception.code, "ZSTD_REQUIRED")
            self.assertEqual(self.consume(gzip.compress(self.data)), [("restore.json", b"{}")])

    def test_large_files_not_retained_in_the_decoder(self):
        raw = io.BytesIO()
        records = {"artifacts/large": os.urandom(reader.BLOCK * 3), "repos/" + "a" * 140: bytes(reader.BLOCK * 8)}
        with tarfile.open(fileobj=raw, mode="w") as tar:
            for name, value in records.items():
                info = tarfile.TarInfo(name)
                info.size = len(value)
                tar.addfile(info, io.BytesIO(value))
        data = gzip.compress(raw.getvalue(), compresslevel=1)
        self.assertEqual(dict(self.consume(data)), records)
        self.reject(data + gzip.compress(b"additional member"))

    def test_failed_restore_does_not_consume_authority(self):
        owner = Factory(self.root / "source")
        owner("project.create", id="preserved")
        authority = Path(json.loads((owner.home / "writer.json").read_bytes())["path"])
        prior = authority.read_bytes()
        identity, backup = self.root / "owner", self.root / "sealed"
        subprocess.run(["age-keygen", "-o", identity], check=True, capture_output=True)
        recipient = subprocess.check_output(["age-keygen", "-y", identity], text=True).strip()
        receipt = owner("backup", output=str(backup), recipient=recipient)
        compressed = subprocess.check_output(["age", "-d", "-i", identity, backup])
        target = Factory(self.root / "target")
        raw = gzip.decompress(compressed)
        damaged = self.root / "damaged"
        for body in [compressed[:-1], compressed + gzip.compress(b""), gzip.compress(raw + b"X" * 512)]:
            damaged.write_bytes(subprocess.check_output(["age", "-r", recipient], input=body))
            digest = hashlib.sha256(damaged.read_bytes()).hexdigest()
            self.assertEqual(target.fail("restore", file=str(damaged), sha256=digest, identity=str(identity)),
                             "INVALID_BACKUP")
            self.assertEqual(authority.read_bytes(), prior)
            self.assertFalse(target("list", kind="project"))
        target("restore", file=str(backup), sha256=receipt["sha256"], identity=str(identity))
        self.assertTrue(target("status")["instance"]["paused"])
        self.assertEqual([p["id"] for p in target("list", kind="project")], ["preserved"])
        self.assertGreater(target("audit.verify")["count"], 0)
