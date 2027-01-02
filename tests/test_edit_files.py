"""A change too large for one request is handed over as a file with its digest, as a release hands the next one to the published program."""

import hashlib
import json
import os
import unittest

from helper import Factory
from test_control import git, patch, repo

LIMIT = 16 << 20  # What the program takes in one request (src/main.rs).


def added(name, text):
    lines = text.splitlines(True)
    return f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join(
        "+" + line for line in lines)


class EditFiles(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        root = self.f.home / "source"
        repo(root, {"readme": "one\n"})
        self.project = self.f("project.adopt", id="docs", branch="main", repos={"site": str(root)},
                              policy=dict(static_only=True))

    def write(self, name, text):
        path = self.f.home / name
        path.write_text(text)
        return dict(file=str(path), sha256=hashlib.sha256(text.encode()).hexdigest())

    def submit(self, edit, scope=("site/readme",)):
        return self.f("ticket.submit", project="docs", title="Take in a change", scope=list(scope), authorized=True,
                      acceptance=["Take in a change"], edits=[{"site": edit}],
                      verification={"Take in a change": dict(path="site/" + scope[0].split("/", 1)[1], equals="")})

    def test_a_change_over_the_limit_of_a_request_is_taken_in_from_its_file(self):
        text = "".join(f"{n:08} {'x' * 90}\n" for n in range(180_000))
        edit = added("big.txt", text)
        self.assertGreater(len(json.dumps(dict(schema=1, op="ticket.submit", args=dict(edits=[{"site": edit}])))), LIMIT)
        # Inline, the request is refused before the factory reads it.
        request = dict(schema=1, op="ticket.submit", args=dict(project="docs", title="Too large", edits=[{"site": edit}]))
        refused = self.f._invoke(dict(op=request["op"], args=request["args"]))
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("request too large", refused.stdout + refused.stderr)
        t = self.submit(self.write("big.patch", edit), scope=("site/big.txt",))
        done = self.f("run", ticket=t["id"], until="commit")
        self.assertEqual(done["state"], "verifying", done)
        commit = self.f("record", kind="candidate", id=done["candidate"])["pins"]["site"]
        mirror = self.project["mirrors"]["site"]
        # git() strips what git prints.
        self.assertEqual(git(mirror, "show", f"{commit}:big.txt"), text.rstrip("\n"))

    def test_a_small_change_is_the_same_from_a_file(self):
        edit = patch("readme", "one\n", "two\n")
        t = self.submit(self.write("small.patch", edit))
        done = self.f("run", ticket=t["id"], until="commit")
        self.assertEqual(done["state"], "verifying", done)
        commit = self.f("record", kind="candidate", id=done["candidate"])["pins"]["site"]
        self.assertEqual(git(self.project["mirrors"]["site"], "show", f"{commit}:readme"), "two")

    def test_a_file_that_is_not_the_one_named_is_refused(self):
        edit = self.write("small.patch", patch("readme", "one\n", "two\n"))
        self.assertEqual(self.f.fail("ticket.submit", project="docs", title="Wrong digest", scope=["site/readme"],
                                     edits=[{"site": dict(edit, sha256="0" * 64)}]), "edit_file_changed")
        t = self.submit(edit)
        # Changed after it was named: the run refuses it, too.
        (self.f.home / "small.patch").write_text(patch("readme", "one\n", "three\n"))
        self.assertEqual(self.f.fail("run", ticket=t["id"], until="commit"), "edit_file_changed")

    def test_only_a_plain_file_named_in_full_is_read(self):
        edit = self.write("small.patch", patch("readme", "one\n", "two\n"))
        link = self.f.home / "link.patch"
        os.symlink(edit["file"], link)
        for wrong in (dict(edit, file="small.patch"), dict(edit, file=str(link)), dict(edit, file=str(self.f.home)),
                      dict(edit, file=str(self.f.home / "missing.patch")), dict(edit, extra=1), dict(file=edit["file"]),
                      dict(edit, sha256=edit["sha256"].upper()), dict(edit, file=5)):
            with self.subTest(wrong=wrong):
                self.assertEqual(self.f.fail("ticket.submit", project="docs", title="Wrong file", scope=["site/readme"],
                                             edits=[{"site": wrong}]), "invalid_edit_file")

    def test_a_folder_is_refused_and_let_go(self):
        import sys
        from helper import ROOT

        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.pop, 0)
        import agents
        from core import Error

        folder = dict(file=str(self.f.home), sha256="0" * 64)
        before = sorted(os.listdir("/dev/fd"))
        for _ in range(3):
            with self.assertRaises(Error) as refused:
                agents.edit_file(folder)
            self.assertEqual(refused.exception.code, "invalid_edit_file")
        # Nothing it opened is left open.
        self.assertEqual(sorted(os.listdir("/dev/fd")), before)
        self.assertEqual(self.f.fail("ticket.submit", project="docs", title="A folder", scope=["site/readme"],
                                     edits=[{"site": folder}]), "invalid_edit_file")

    def test_a_file_that_is_not_text_is_refused(self):
        path = self.f.home / "binary.patch"
        path.write_bytes(b"\xff\xfe")
        edit = dict(file=str(path), sha256=hashlib.sha256(b"\xff\xfe").hexdigest())
        self.assertEqual(self.f.fail("ticket.submit", project="docs", title="Not text", scope=["site/readme"],
                                     edits=[{"site": edit}]), "invalid_edit_file")


if __name__ == "__main__":
    unittest.main()
