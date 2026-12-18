"""Exercise the bounded response channel without invoking a subscription."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

from helper import ROOT

sys.path.insert(0, str(ROOT / "engine"))
import agents
import response_edits
from core import Error


class ResponseEdits(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = dict(repo=self.root)
        self.path = self.root / "app.py"
        self.path.write_bytes(b"def x():\r\n    return 0\r\n")
        (self.root / "other").write_text("unchanged")
        self.input = response_edits.offer(["repo/app.py"], self.paths, agents.tree(self.paths))
        self.edit = dict(path="repo/app.py", before="return 0", after="return 1")

    def test_response_modes_and_scope(self):
        self.assertEqual(list(self.input["files"]), ["repo/app.py"])
        text = json.dumps(dict(edits=[self.edit]))
        for provider in ("codex","claude"):
            with self.subTest(provider=provider):
                self.path.write_bytes(self.input["files"]["repo/app.py"].encode())
                answer = dict(type="item.completed", item=dict(type="agent_message",text=text)) if provider=="codex" else dict(result=text)
                response_edits.apply(provider, json.dumps(answer).encode(), self.input, self.paths)
                self.assertEqual(self.path.read_bytes(), b"def x():\r\n    return 1\r\n")
                self.assertEqual((self.root/"other").read_text(),"unchanged")

    def test_refuse_ambiguous_and_foreign_edits(self):
        for bad in [dict(before=" "),dict(before="missing"),dict(path="repo/other"),dict(path="../app.py"),
                    dict(after="\0"),dict(after=2)]:
            edits = [self.edit, dict(self.edit, **bad)]
            with self.assertRaises(Error):
                response_edits.apply("claude", json.dumps(dict(result=json.dumps(dict(edits=edits)))),
                                     self.input, self.paths)
            self.assertEqual(self.path.read_bytes(),self.input["files"]["repo/app.py"].encode())
        self.path.write_bytes(bytes(131073))
        with self.assertRaisesRegex(Error,"response_scope_too_large"):
            response_edits.offer(["repo/*"], self.paths, agents.tree(self.paths))
