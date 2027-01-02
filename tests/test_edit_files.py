"""A change too large for one request is handed over as a file with its digest, as a release hands the next one to the published program."""

import hashlib
import json
import os
import threading
import unittest
from unittest import mock

from helper import Factory
from test_control import git, patch, repo

LIMIT = 16 << 20  # What the program takes in one request (src/main.rs).


def added(name, text):
    lines = text.splitlines(True)
    return f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join(
        "+" + line for line in lines)


def engine(test):
    """The engine's agents and work, in this process."""
    import sys
    from helper import ROOT

    sys.path.insert(0, str(ROOT / "engine"))
    test.addCleanup(sys.path.remove, str(ROOT / "engine"))
    import agents
    import work
    return agents, work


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
        agents, _ = engine(self)
        from core import Error

        folder = dict(file=str(self.f.home), sha256="0" * 64)
        before = sorted(os.listdir("/dev/fd"))
        for keep in (True, False, True):
            with self.assertRaises(Error) as refused:
                agents.edit_file(folder, keep)
            self.assertEqual(refused.exception.code, "invalid_edit_file")
        # Nothing it opened is left open.
        self.assertEqual(sorted(os.listdir("/dev/fd")), before)
        self.assertEqual(self.f.fail("ticket.submit", project="docs", title="A folder", scope=["site/readme"],
                                     edits=[{"site": folder}]), "invalid_edit_file")

    def test_a_fifo_or_a_device_is_refused_without_waiting(self):
        agents, _ = engine(self)
        from core import Error

        fifo = self.f.home / "edit.fifo"
        os.mkfifo(fifo)
        for path in (str(fifo), os.devnull):
            with self.subTest(path=path):
                outcome = []

                def read():
                    try:
                        agents.edit_file(dict(file=path, sha256="0" * 64), False)
                    except Error as e:
                        outcome.append(e.code)

                reader = threading.Thread(target=read, daemon=True)
                reader.start()
                reader.join(10)
                if reader.is_alive():
                    # Opened for reading without O_NONBLOCK, a FIFO waits for a writer. Be that writer, so the test ends.
                    os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
                    reader.join(10)
                    self.fail(f"{path} held the factory up")
                self.assertEqual(outcome, ["invalid_edit_file"])
                self.assertEqual(self.f.fail("ticket.submit", project="docs", title="Not a file", scope=["site/readme"],
                                             edits=[{"site": dict(file=path, sha256="0" * 64)}]), "invalid_edit_file")

    def test_a_file_over_the_limit_is_refused_without_reading_it_all(self):
        agents, _ = engine(self)
        from core import Error

        big = self.f.home / "big.patch"
        with open(big, "wb") as f:  # Sparse: nothing is written but its end.
            f.truncate(agents.EDIT_FILE + 1)
        whole = hashlib.sha256()
        with open(big, "rb") as f:
            while piece := f.read(1 << 20):
                whole.update(piece)
        edit = dict(file=str(big), sha256=whole.hexdigest())
        self.assertEqual(self.f.fail("ticket.submit", project="docs", title="Too large", scope=["site/readme"],
                                     edits=[{"site": edit}]), "invalid_edit_file")
        # However large the file, no more is read than one byte over the limit, and in pieces.
        with open(big, "r+b") as f:
            f.truncate(4 * agents.EDIT_FILE)
        asked, read = [], os.read

        def counted(fd, n):
            asked.append(n)
            return read(fd, n)

        for keep in (True, False):
            asked.clear()
            with mock.patch.object(agents.os, "read", counted), self.assertRaises(Error) as refused:
                agents.edit_file(dict(edit, sha256="0" * 64), keep)
            self.assertEqual(refused.exception.code, "invalid_edit_file")
            self.assertEqual(sum(asked), agents.EDIT_FILE + 1)
            self.assertLessEqual(max(asked), agents.PIECE)
        # Exactly the limit is taken.
        with open(big, "r+b") as f:
            f.truncate(agents.EDIT_FILE)
        whole = hashlib.sha256()
        with open(big, "rb") as f:
            while piece := f.read(1 << 20):
                whole.update(piece)
        self.assertIsNone(agents.edit_file(dict(edit, sha256=whole.hexdigest()), False))

    def test_only_the_owner_names_a_file(self):
        agents, work = engine(self)
        from core import Context, Error

        c = Context(self.f.home / "inside", "initial", True)
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        c.call("project.create", dict(id="docs"))
        edit = self.write("small.patch", patch("readme", "one\n", "two\n"))
        t = c.call("ticket.submit", dict(project="docs", title="By the owner", scope=["app/readme"], edits=[{"app": "x\ny"}]))
        for role in ("worker", "conversation", "outside"):
            c.role = role
            with self.subTest(role=role):
                for op, args in (("ticket.submit", dict(project="docs", title="Not the owner", scope=["app/readme"],
                                                        edits=[{"app": edit}])),
                                 ("ticket.revise", dict(ticket=t["id"], expected=c.need("ticket", t["id"])["rev"],
                                                        changes=dict(edits=[{"app": edit}])))):
                    with self.assertRaises(Error) as refused:
                        c.call(op, args)
                    self.assertEqual(refused.exception.code, "DENIED", op)
        c.role = "owner"
        # At submit and revise nothing of the file is kept.
        with mock.patch.object(agents, "edit_file", wraps=agents.edit_file) as checked:
            c.call("ticket.submit", dict(project="docs", title="By the owner", scope=["app/readme"], edits=[{"app": edit}]))
        self.assertEqual(checked.call_args_list, [mock.call(edit, keep=False)])
        self.assertEqual(c.call("ticket.revise", dict(ticket=t["id"], expected=c.need("ticket", t["id"])["rev"],
                                                     changes=dict(edits=[{"app": edit}])))["edits"], [{"app": edit}])

    def test_a_revised_edit_is_checked_too(self):
        edit = self.write("small.patch", patch("readme", "one\n", "two\n"))
        t = self.submit(patch("readme", "one\n", "two\n"))
        for wrong, code in ((dict(edit, sha256="0" * 64), "edit_file_changed"), (dict(edit, file="small.patch"), "invalid_edit_file"),
                            (dict(file=str(self.f.home), sha256="0" * 64), "invalid_edit_file")):
            with self.subTest(wrong=wrong):
                self.assertEqual(self.f.fail("ticket.revise", ticket=t["id"], expected=self.f("record", kind="ticket", id=t["id"])["rev"],
                                             changes=dict(edits=[{"site": wrong}])), code)
        revised = self.f("ticket.revise", ticket=t["id"], expected=self.f("record", kind="ticket", id=t["id"])["rev"],
                         changes=dict(edits=[{"site": edit}]))
        self.assertEqual(revised["edits"], [{"site": edit}])

    def test_a_relative_path_is_refused_even_where_it_exists(self):
        agents, _ = engine(self)
        from core import Error

        edit = self.write("small.patch", patch("readme", "one\n", "two\n"))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.f.home)  # Where "small.patch" is that very file.
        for relative in ("small.patch", "./small.patch", "source/../small.patch"):
            with self.subTest(relative=relative):
                self.assertTrue(os.path.exists(relative))
                with self.assertRaises(Error) as refused:
                    agents.edit_file(dict(edit, file=relative), False)
                self.assertEqual(refused.exception.code, "invalid_edit_file")

    def test_a_client_can_tell_that_a_file_can_be_named(self):
        agents, _ = engine(self)
        self.assertEqual(self.f("help")["features"]["edit_file"], dict(max_bytes=agents.EDIT_FILE))

    def test_the_offline_agent_gets_utf8_not_escapes(self):
        import sqlite3

        text = "".join(f"{n:05} {'я' * 40}\n" for n in range(2000))
        edit = added("wide.txt", text)
        t = self.submit(self.write("wide.patch", edit), scope=("site/wide.txt",))
        done = self.f("run", ticket=t["id"], until="commit")
        self.assertEqual(done["state"], "verifying", done)
        commit = self.f("record", kind="candidate", id=done["candidate"])["pins"]["site"]
        self.assertEqual(git(self.project["mirrors"]["site"], "show", f"{commit}:wide.txt"), text.rstrip("\n"))
        db = sqlite3.connect(self.f.home / "state.db")
        self.addCleanup(db.close)
        sent = [json.loads(data)["body"]["assignment_bytes"]
                for (data,) in db.execute("select data from events where kind='worker_span'")]
        # As UTF-8 the patch is its own size and a little; as \u escapes every "я" would be six bytes, not two.
        self.assertEqual(len(sent), 1)
        self.assertLess(sent[0], len(edit.encode()) + len(json.dumps(edit)) // 4)

    def test_a_character_across_pieces_is_text_and_one_cut_short_is_not(self):
        agents, _ = engine(self)
        from core import Error

        for wide in ("é", "😀"):
            for before in range(1, len(wide.encode())):
                text = "x" * (agents.PIECE - before) + wide + "\n"  # The character's bytes fall in two pieces.
                with self.subTest(wide=wide, before=before):
                    edit = self.write("across.patch", text)
                    self.assertIsNone(agents.edit_file(edit, False))
                    self.assertEqual(agents.edit_file(edit, True), text)
        for cut in ("é".encode()[:1], "😀".encode()[:3]):
            data = b"x" * 10 + cut  # Ends inside a character: only the decoder's last step sees it.
            path = self.f.home / "cut.patch"
            path.write_bytes(data)
            edit = dict(file=str(path), sha256=hashlib.sha256(data).hexdigest())
            for keep in (False, True):
                with self.subTest(cut=cut, keep=keep), self.assertRaises(Error) as refused:
                    agents.edit_file(edit, keep)
                self.assertEqual(refused.exception.code, "invalid_edit_file")

    def test_a_read_that_fails_is_refused_and_let_go(self):
        agents, _ = engine(self)
        from core import Error

        edit = self.write("small.patch", patch("readme", "one\n", "two\n"))
        before = sorted(os.listdir("/dev/fd"))
        for keep in (False, True):
            with mock.patch.object(agents.os, "read", side_effect=OSError(5, "Input/output error")), \
                    self.subTest(keep=keep), self.assertRaises(Error) as refused:
                agents.edit_file(edit, keep)
            self.assertEqual(refused.exception.code, "invalid_edit_file")
        self.assertEqual(sorted(os.listdir("/dev/fd")), before)

    def test_text_that_cannot_be_utf8_keeps_its_escapes(self):
        agents, _ = engine(self)
        from core import canonical

        wide = dict(patches={"app": "я\n"})
        self.assertEqual(agents.assignment(wide, "offline"), '{"patches":{"app":"я\\n"}}'.encode())
        lone = dict(patches={"app": "\ud800\n"})  # A lone surrogate has no UTF-8.
        self.assertEqual(agents.assignment(lone, "offline"), canonical(lone).encode())
        self.assertEqual(json.loads(agents.assignment(lone, "offline")), lone)
        # Every other agent reads the escapes, as before.
        self.assertEqual(agents.assignment(wide, "claude"), canonical(wide).encode())

    def test_a_file_that_is_not_text_is_refused(self):
        path = self.f.home / "binary.patch"
        path.write_bytes(b"\xff\xfe")
        edit = dict(file=str(path), sha256=hashlib.sha256(b"\xff\xfe").hexdigest())
        self.assertEqual(self.f.fail("ticket.submit", project="docs", title="Not text", scope=["site/readme"],
                                     edits=[{"site": edit}]), "invalid_edit_file")
        # As the run reads it, too.
        agents, _ = engine(self)
        from core import Error

        for keep in (True, False):
            with self.assertRaises(Error) as refused:
                agents.edit_file(edit, keep)
            self.assertEqual(refused.exception.code, "invalid_edit_file")


if __name__ == "__main__":
    unittest.main()
