"""A rollback reader must recover both kinds of source index without changing policy."""

from contextlib import closing
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zlib

from helper import ROOT


class IndexRows(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.remove, str(ROOT / "engine"))
        import core
        import index_rows

        self.core, self.codec = core, index_rows
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "original"
        self.sources = {"manual": "a" * 40}
        self.rows = [dict(repo="manual", revision=self.sources["manual"], kind="observed",
                          path="room.md", line=n, text=f"réserver atelier {n}") for n in range(60)]
        self.raw = core.canonical(self.rows).encode()
        self.stored = zlib.compress(self.raw)
        self.spec = dict(codec="zlib-json-v1", bytes=len(self.raw), sha256=core.digest(self.raw))

    def open(self, home=None, init=True):
        return closing(self.core.Context(home or self.home, self.core.uid(), init))

    @staticmethod
    def version(c):
        return c.db.execute("pragma user_version").fetchone()[0]

    def record(self, c, packed=True):
        row = dict(sources=self.sources, rows=len(self.rows))
        if packed:
            row.update(row_encoding=self.spec, blob=c.blob(self.stored))
        else:
            row.update(blob=c.blob(self.raw))
        return c.put("index", "notes", row)

    @staticmethod
    def search(c):
        return c.call("ontology.search", dict(project="notes", query="atelier", limit=8))

    def test_plain_writes_keep_the_old_floor_and_same_search_results(self):
        with self.open() as c:
            c.call("project.create", dict(id="notes"))
            self.assertNotIn("row_encoding", c.need("index", "notes"))
            self.assertEqual(self.version(c), 1)
            self.record(c, False)
            answer = self.search(c)
            self.assertEqual(answer["sources"], self.rows[:8])
            self.record(c)
            with self.assertRaisesRegex(self.core.Error, "INCOMPATIBLE"):
                self.search(c)
            c.db.execute("pragma user_version=4")
            self.assertEqual(self.search(c), answer)

    def test_two_digests_lengths_and_exact_stream_boundary(self):
        with self.open() as c:
            c.db.execute("pragma user_version=4")
            row = self.record(c)
            self.assertEqual(self.codec.read(c, row), self.rows)
            for bad in (self.stored[:-1], self.stored + b"x", self.stored * 2, b"broken", zlib.compress(b"x" * 500000)):
                with self.assertRaisesRegex(self.core.Error, "invalid_index"):
                    self.codec.decode(row, bad)
            for change in (dict(bytes=True), dict(bytes=0), dict(bytes=len(self.raw) - 1),
                           dict(bytes=len(self.raw) + 1), dict(bytes=64 * 1024**2 + 1), dict(sha256="0" * 64)):
                with self.assertRaisesRegex(self.core.Error, "invalid_index"):
                    self.codec.decode(dict(row, row_encoding=dict(self.spec, **change)), self.stored)
            for spec in (None, {}, dict(self.spec, codec="future"), dict(self.spec, extra=True)):
                with self.assertRaisesRegex(self.core.Error, "INCOMPATIBLE"):
                    self.codec.decode(dict(row, row_encoding=spec), self.stored)
            for count in (True, 0, len(self.rows) + 1):
                with self.assertRaisesRegex(self.core.Error, "invalid_index"):
                    self.codec.decode(dict(row, rows=count), self.stored)
            (self.home / "artifacts" / row["blob"]).write_bytes(b"changed")
            with self.assertRaisesRegex(self.core.Error, "artifact_corrupt"):
                self.codec.read(c, row)

    def test_invalid_logical_payload_with_matching_checksums(self):
        with self.open() as c:
            row = self.record(c)
            for data in (b"x" * 2048, b'{"text":"' + b"x" * 2048 + b'"}'):
                spec = dict(self.spec, sha256=self.core.digest(data), bytes=len(data))
                with self.assertRaisesRegex(self.core.Error, "invalid_index"):
                    self.codec.decode(dict(row, row_encoding=spec), zlib.compress(data))

    def test_reject_wrong_reference_or_malformed_rows_even_with_a_valid_stream(self):
        with self.open() as c:
            row = self.record(c)
            for update in (dict(repo="unseen"), dict(revision="b" * 40), dict(line=True), dict(text=None)):
                data = self.core.canonical([dict(self.rows[0], **update), *self.rows[1:]]).encode()
                spec = dict(self.spec, sha256=self.core.digest(data), bytes=len(data))
                with self.assertRaisesRegex(self.core.Error, "invalid_index"):
                    self.codec.decode(dict(row, row_encoding=spec), zlib.compress(data))

    def test_configuration_and_repeated_setup_never_lower_reader_floor(self):
        import execution

        with self.open() as c:
            c.db.execute("pragma user_version=4")
            c.commit()
        with self.open() as c:
            with self.assertRaises(self.core.Error) as error:
                execution.require_configured(c)
            self.assertEqual(error.exception.code, "execution_not_configured")
            args = dict(expected=0, settings=dict(providers=["docker"]))
            preview = c.call("execution.configure", args)
            self.assertEqual(preview["scope"]["minimum_reader"], 4)
            c.call("execution.configure", dict(args, approve=preview["approve"]))
            execution.require_configured(c)
            self.assertEqual(self.version(c), 4)

    def test_restore_checks_retired_revisions_after_a_plain_reindex(self):
        with self.open() as c:
            c.db.execute("pragma user_version=4")
            row = self.record(c)
            self.record(c, False)
            self.codec.check_restore(c, self.home, 4)
            (self.home / "artifacts" / row["blob"]).unlink()
            with self.assertRaisesRegex(self.core.Error, "missing_artifact"):
                self.codec.check_restore(c, self.home, 4)

    def export(self, c):
        key, archive = self.root / "key", self.root / "backup"
        subprocess.run(["age-keygen", "-o", key], check=True, capture_output=True)
        recipient = subprocess.check_output(["age-keygen", "-y", key], text=True).strip()
        receipt = c.call("backup", dict(output=str(archive), recipient=recipient))
        c.commit()
        return dict(file=str(archive), identity=str(key), sha256=receipt["sha256"])

    def test_corrupt_retired_object_blocks_recovery_before_authority_transfer(self):
        with self.open() as c:
            c.call("project.create", dict(id="notes"))
            c.db.execute("pragma user_version=4")
            old = self.record(c)
            self.record(c, False)
            c.commit()
            (self.home / "artifacts" / old["blob"]).write_bytes(b"wrong revision")
            args = self.export(c)
            expected = self.search(c)
        with self.open(self.root / "incomplete") as c:
            c.commit()
            with self.assertRaisesRegex(self.core.Error, "artifact_corrupt"):
                c.call("restore", args)
        with self.open(init=False) as c:
            self.assertEqual(self.search(c), expected)
            c.call("audit.verify", {})

    def test_backup_restores_a_readable_index_and_the_minimum_version(self):
        with self.open() as c:
            c.call("project.create", dict(id="notes"))
            c.db.execute("pragma user_version=4")
            self.record(c)
            expected = self.search(c)
            c.commit()
            before = c.call("audit.verify", {})
            args = self.export(c)
        self.home.rename(self.root / "offline")
        restored = self.root / "restored"
        with self.open(restored) as c:
            c.commit()
            result = c.call("restore", args)
            self.assertEqual(result["snapshot_audit"], before)
            c.commit()
        with self.open(restored, init=False) as c:
            self.assertEqual(self.version(c), 4)
            self.assertTrue(c.need("system", "instance")["paused"])
            self.assertEqual(self.search(c), expected)
