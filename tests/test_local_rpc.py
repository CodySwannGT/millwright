"""A long checkout can run local RPCs even when no Unix socket name would fit."""
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest

from helper import BIN


class LongHome(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = directory / ("private-" * 17)
        self.home.mkdir(mode=0o700)

    def rpc(self):
        result = subprocess.run([BIN, "rpc"], env=dict(os.environ, MW_HOME=str(self.home)),
                                input=json.dumps(dict(schema=1, op="setup", args={})), text=True,
                                capture_output=True, timeout=30)
        return json.loads(result.stdout)

    def test_private_setup(self):
        self.assertTrue(self.rpc()["ok"])
        self.assertTrue((self.home / "state.db").is_file())

    def test_broken_symlink_is_not_a_local_fallback(self):
        (self.home / "mw.sock").symlink_to("absent")
        self.assertEqual(self.rpc()["reason"], "transport")
        self.assertFalse((self.home / "state.db").exists())

    def test_regular_file_is_preserved(self):
        reserved = self.home / "mw.sock"
        reserved.write_bytes(b"occupied")
        self.assertEqual(self.rpc()["reason"], "transport")
        self.assertEqual(reserved.read_bytes(), b"occupied")
        self.assertFalse((self.home / "state.db").exists())

    def test_live_socket_via_a_short_alias_keeps_authority(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as short:
            alias = Path(short) / "home"
            alias.symlink_to(self.home, target_is_directory=True)
            with socket.socket(socket.AF_UNIX) as service:
                service.bind(str(alias / "mw.sock"))
                service.listen()
                self.assertTrue((self.home / "mw.sock").is_socket())
                self.assertEqual(self.rpc()["reason"], "transport")
                self.assertFalse((self.home / "state.db").exists())
