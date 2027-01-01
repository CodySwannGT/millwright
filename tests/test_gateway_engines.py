"""`millwright gateway list`, `call` and `mcp` in Rust against scripts/gateway.py (#234).

A stand-in gateway on a Unix socket answers each request with the next scripted reply and keeps
every request line. Each case runs through the script (`MW_ENGINE=python`) and through Rust with
the same replies. Output, exit status and the requests the gateway received must be identical.
Command lines the port leaves to the script must be left to it, with a line in the private
fallback record and nothing else.
"""
import json
import os
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from helper import BIN, reproduced_python


class Stand:
    """A gateway that answers each connection with the next scripted reply."""

    def __init__(self, path, replies):
        self.replies, self.seen = list(replies), []
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.bind(str(path))
        self.sock.listen(8)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn, conn.makefile("rb") as stream:
                self.seen.append(stream.readline())
                reply = self.replies.pop(0) if self.replies else b""
                try:
                    conn.sendall(reply)
                except OSError:  # The client stops reading after 65537 bytes.
                    pass

    def close(self):
        self.sock.close()


OK_LIST = b'{"ok":true,"result":[{"operation":"views.read","fields":["views"]},{"operation":"\\u00e9t\\u00e9","fields":[]}]}\n'
# The deepest values a reply line of 65537 bytes can hold.
DEEP_DICT = b'{"ok":true,"result":' + b'{"":' * 13000 + b'1' + b'}' * 13000 + b'}\n'
DEEP_LIST = b'{"ok":true,"result":' + b'[' * 32700 + b']' * 32700 + b'}\n'
OK_CALL = b'{"ok": true, "result": {"views": 12345678901234567890, "rate": 1.5e3, "note": "caf\\u00e9 \\ud83d\\ude00", "x": null, "z": -0.0, "w": [0.0, -0e3, 1.5e-7]}}\n'


class GatewayEngines(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.cases = 0
        python = reproduced_python()
        if python is None:
            self.fail("needs Python 3.14, the version the port reproduces: set MW_PYTHON314")
        self.path = f"{python}:{os.environ['PATH']}"

    def fallbacks(self):
        path = self.root / "home.engine-fallbacks.jsonl"
        return [json.loads(line)["op"] for line in path.read_text().splitlines()] if path.exists() else []

    def side(self, engine, argv, replies, stdin):
        path = self.root / f"gw-{engine}-{self.cases}"
        stand = Stand(path, replies)
        try:
            env = dict(os.environ, MW_HOME=str(self.home), PATH=self.path)
            env.pop("MW_ENGINE", None)
            if engine == "python":
                env["MW_ENGINE"] = "python"
            args = [a.replace("SOCKET", str(path)) for a in argv]
            p = subprocess.run([BIN, "gateway", *args], input=stdin, capture_output=True, env=env, timeout=120)
        finally:
            stand.close()
        return p, stand.seen

    def case(self, *argv, replies=(), stdin=b"", declined=False):
        self.cases += 1
        before = len(self.fallbacks())
        (py, py_seen), (rs, rs_seen) = (self.side("python", argv, replies, stdin),
                                        self.side("rust", argv, replies, stdin))
        self.assertEqual((rs.returncode, rs.stdout), (py.returncode, py.stdout), (argv, replies, py.stderr, rs.stderr))
        if not declined:
            self.assertEqual(rs.stderr, py.stderr, argv)
        self.assertEqual(rs_seen, py_seen, argv)
        self.assertEqual(self.fallbacks()[before:], ["gateway"] if declined else [], argv)
        return py.stdout.decode()

    def test_cli(self):
        self.assertIn('"views.read"', self.case("list", "--socket", "SOCKET", replies=[OK_LIST]))
        self.assertIn("12345678901234567890", self.case("call", "--operation", "views.read", "--socket=SOCKET",
                                                        replies=[OK_CALL]))
        self.case("call", "--socket", "SOCKET", "--operation", "v\u00e9ws \u2603", replies=[OK_CALL])
        for reply in (b'{"ok":false,"reason":"gateway_denied"}\n', b'{"ok":false,"reason":"other"}\n',
                      b'{"ok":0}\n', b'not json\n', b'[1]\n', b'"text"\n', b'{"ok":true}\n', b'',
                      b'{"ok":true,"result":NaN}\n', b'{"ok":true,"result":1e400}\n',
                      b'{"ok":true,"ok":true,"result":1}\n', b'{"ok":true,"result":{"a":1,"a":2}}\n',
                      b'\xef\xbb\xbf{"ok":true,"result":2}\n', b'{"ok":true,"result":3}', b'{"ok":true,"result":"\xff"}\n',
                      b'{"ok":true,"result":[' + b'1,' * 40000 + b'1]}\n', b'{"ok":[],"reason":"gateway_denied"}\n',
                      DEEP_DICT, DEEP_LIST):
            self.case("call", "--operation", "views.read", "--socket", "SOCKET", replies=[reply])
        self.case("list", "--socket", str(self.root / "nowhere"))
        self.case("list", "--socket", "")
        # Left to the script before any effect.
        self.case("list", declined=True)
        self.case("list", "--sock", "SOCKET", replies=[OK_LIST], declined=True)
        self.case("call", "--socket", "SOCKET", declined=True)
        self.case("call", "--socket", "SOCKET", "--operation", "-x", replies=[OK_CALL], declined=True)
        self.case("list", "--remote", str(self.root / "remote.json"), declined=True)
        self.case("list", "--socket", "SOCKET", "--remote", "x", declined=True)
        self.case("-h", declined=True)
        self.case("audit", "--home", str(self.root / "gw"), declined=True)

    def test_mcp(self):
        def lines(*messages):
            return b"".join((m if isinstance(m, bytes) else json.dumps(m).encode()) + b"\n" for m in messages)
        init = dict(jsonrpc="2.0", id=1, method="initialize",
                    params=dict(protocolVersion="2025-06-18", capabilities={}, clientInfo=dict(name="t")))
        ready = dict(jsonrpc="2.0", method="notifications/initialized")
        call = lambda i, **args: dict(jsonrpc="2.0", id=i, method="tools/call",
                                      params=dict(name="gateway_call", arguments=args))
        session = lines(
            dict(jsonrpc="2.0", id="p", method="ping"),
            dict(jsonrpc="2.0", id=2, method="tools/list"),
            init, init, ready,
            dict(jsonrpc="2.0", id=3, method="tools/list"),
            dict(jsonrpc="2.0", id=4, method="tools/list", params=dict(cursor="x")),
            dict(jsonrpc="2.0", id=41, method="tools/list", params=dict(cursor=None)),
            dict(jsonrpc="2.0", id=42, method="tools/list", params=dict(cursor=0)),
            dict(jsonrpc="2.0", id=5, method="tools/call", params=dict(name="gateway_list", arguments={})),
            call(6, operation="views.read"), call(7, operation="views.read"), call(8, operation="views.read"),
            call(9, operation="views.read"), call(91, operation="d"), call(92, operation="l"), call(10, operation=5), call(11, operation="a", extra=1),
            dict(jsonrpc="2.0", id=12, method="tools/call", params=dict(name="nope")),
            dict(jsonrpc="2.0", id=13, method="tools/call", params=dict(name="gateway_list", arguments=[])),
            dict(jsonrpc="2.0", id=14, method="tools/call", params=dict(name="gateway_list", other=1)),
            dict(jsonrpc="2.0", id=True, method="ping"), dict(jsonrpc="2.0", id=1.5, method="ping"),
            dict(jsonrpc="2.0", id=12345678901234567890123, method="ping"),
            dict(jsonrpc="2.0", id="\ud800x", method="ping"),
            dict(jsonrpc="2.0", id=15, method="ping", params=[]),
            dict(jsonrpc="2.0", id=16, method="other"), dict(jsonrpc="2.0", id=17),
            dict(jsonrpc="2.0", result=1), dict(jsonrpc="1.0", id=18, method="ping"), [1], "x",
            b'{"jsonrpc":"2.0","id":19,"id":20,"method":"ping"}', b'{"jsonrpc":"2.0","id":21,"method":"ping",}',
            b'\xef\xbb\xbf{"jsonrpc":"2.0","id":22,"method":"ping"}', b'{"jsonrpc":"2.0","id":23,"method":"ping","x":NaN}',
            b'\xff', b"", b"   ", b"x" * 70000, dict(jsonrpc="2.0", id=24, method="ping"),
            b'{"jsonrpc":"2.0","id":' + b"[" * 30000 + b"]" * 30000 + b',"method":"ping"}',
        ) + b'{"jsonrpc":"2.0","id":25,"method":"ping"}'
        replies = [OK_LIST, OK_CALL, b'{"ok":false,"reason":"gateway_denied"}\n', b'{"ok":true,"result":NaN}\n',
                   b'{"ok":true,"result":{"a":1,"a":1}}\n', DEEP_DICT, DEEP_LIST]
        out = self.case("mcp", "--socket", "SOCKET", replies=replies, stdin=session)
        self.assertGreater(out.count("\n"), 30)
        self.assertIn("gateway_denied", out)
        self.assertIn("duplicate_field", out)
        self.case("mcp", "--socket", str(self.root / "nowhere"), stdin=lines(init, ready, call(1, operation="x")))
        # The rate limit: 90 calls a minute.
        many = lines(init, ready, *[call(i, operation="v") for i in range(2, 95)])
        out = self.case("mcp", "--socket", "SOCKET", replies=[OK_CALL] * 95, stdin=many)
        self.assertIn("rate_limited", out)


if __name__ == "__main__":
    unittest.main()
