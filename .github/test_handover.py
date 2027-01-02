"""The release recipe hands a change over inline or as a file, and never sends one inline that one request cannot hold
(scripts/handover.py, used by .github/previous.py and scripts/dogfood.py)."""
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import handover  # noqa: E402

FEATURE = dict(features=dict(edit_file=dict(max_bytes=128 << 20)))


def request(edit):
    return dict(schema=1, op="ticket.submit", args=dict(project="source", title="Take in this source", edits=[{"app": edit}]))


class Handover(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_without_the_flag_a_change_that_fits_goes_inline(self):
        patch = "diff --git a/a b/a\n" + "+x\n" * 1000
        self.assertEqual(handover.edit(patch, dict(operations={}), self.folder, request), patch)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_without_the_flag_a_change_too_large_for_a_request_stops_before_it_is_sent(self):
        sent = []

        def counted(edit):
            sent.append(edit)
            return request(edit)

        # Under the limit as bytes, over it as a request: its escapes count.
        patch = "é" * (3 << 20)
        self.assertLess(len(patch.encode()), handover.REQUEST)
        for described in (dict(operations={}), dict(features={}), dict(features=None),
                          dict(operations={"ticket.submit": "an edit is a patch, or {file,sha256}"})):
            with self.subTest(described=described), self.assertRaises(handover.TooLarge) as stopped:
                handover.edit(patch, described, self.folder, counted)
            self.assertIn("one request holds", str(stopped.exception.code))
            self.assertIn("features.edit_file", str(stopped.exception.code))
        self.assertEqual(list(self.folder.iterdir()), [])
        # It is measured, never sent: the caller's request() only builds it.
        self.assertTrue(all(edit == patch for edit in sent))

    def test_the_limit_is_the_request_as_sent(self):
        overhead = len(json.dumps(request("")).encode())
        fits = "x" * (handover.REQUEST - overhead)
        self.assertEqual(handover.edit(fits, {}, self.folder, request), fits)
        with self.assertRaises(handover.TooLarge):
            handover.edit(fits + "x", {}, self.folder, request)

    def test_with_the_flag_the_change_goes_as_a_private_file_with_its_digest(self):
        patch = "diff --git a/a b/a\n" + "+я\n" * (9 << 20)
        self.assertGreater(len(json.dumps(request(patch))), handover.REQUEST)
        edit = handover.edit(patch, FEATURE, self.folder, request)
        self.assertEqual(edit, dict(file=str(self.folder / "change.patch"), sha256=hashlib.sha256(patch.encode()).hexdigest()))
        self.assertEqual((self.folder / "change.patch").read_text(), patch)
        self.assertEqual(stat.S_IMODE(os.stat(self.folder / "change.patch").st_mode), 0o600)
        # Small changes go as a file too: one way for every size where the controller has it.
        self.assertIsInstance(handover.edit("x\ny\n", FEATURE, Path(self.enterContext(tempfile.TemporaryDirectory())),
                                            request), dict)

    def test_with_the_flag_a_change_over_its_limit_stops(self):
        with self.assertRaises(handover.TooLarge) as stopped:
            handover.edit("x" * 11, dict(features=dict(edit_file=dict(max_bytes=10))), self.folder, request)
        self.assertIn("10 bytes at most", str(stopped.exception.code))
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_a_flag_that_is_not_understood_stops(self):
        for feature in (True, {}, dict(max_bytes="128"), dict(max_bytes=1.5)):
            with self.subTest(feature=feature), self.assertRaises(handover.TooLarge):
                handover.edit("x", dict(features=dict(edit_file=feature)), self.folder, request)

    def test_both_scripts_hand_over_through_it(self):
        root = Path(__file__).resolve().parents[1]
        for script in (root / ".github/previous.py", root / "scripts/dogfood.py"):
            text = script.read_text()
            with self.subTest(script=script.name):
                self.assertIn("handover.edit(", text)
                self.assertNotIn("{file,sha256}", text)


if __name__ == "__main__":
    unittest.main()
