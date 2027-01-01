"""`millwright gateway list`, `call` and `mcp --remote` in Rust against scripts/gateway.py (#234).

A stand-in TLS gateway, with certificates from a throwaway `openssl ca`, answers each connection
with the next scripted reply and records what reached it: the request line and the client
certificate, or a failed handshake. Each case runs through the script (`MW_ENGINE=python`) and
through Rust against a fresh stand-in. Output, exit status and what the gateway saw must be
identical. A client the port leaves to the script must be left to it before anything is sent,
with a line in the private fallback record.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest

from helper import BIN, reproduced_python

GOOD = dict(subjectAltName="IP:127.0.0.1", basicConstraints="critical,CA:FALSE",
            extendedKeyUsage="serverAuth")
NOW = ("20250101000000Z", "20991231000000Z")


class Stand:
    """A TLS gateway that answers each connection with the next scripted reply."""

    def __init__(self, cert, key, replies, client_ca, tls12=False, address="127.0.0.1"):
        self.replies, self.seen = list(replies), []
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        if tls12:
            ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.verify_mode = ssl.CERT_OPTIONAL
        ctx.load_verify_locations(client_ca)
        self.ctx = ctx
        self.sock = socket.create_server((address, 0))
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                if self.stop.is_set():
                    return  # Nothing pending: every connection made has been recorded.
                continue
            except OSError:
                return
            conn.settimeout(10)
            try:
                with self.ctx.wrap_socket(conn, server_side=True) as tls:
                    peer = tls.getpeercert(True)
                    with tls.makefile("rb") as stream:
                        line = stream.readline(70000)
                    self.seen.append((line, hashlib.sha256(peer).hexdigest() if peer else None))
                    reply = self.replies.pop(0) if self.replies else b""
                    if reply:
                        tls.sendall(reply)
            except (ssl.SSLError, OSError):
                self.seen.append("no request")

    def close(self):
        self.stop.set()
        self.thread.join(30)
        self.sock.close()


class RemoteEngines(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name).resolve()
        python = reproduced_python()
        cls.python = python
        cls.path = f"{python}:{os.environ['PATH']}" if python else None
        cls.ca = cls.root / "ca"
        cls.ca.mkdir()
        cls.n = 0

    @classmethod
    def cert(cls, ext=GOOD, dates=NOW, key="rsa:2048"):
        """A self-signed server certificate and its key, as `openssl ca -selfsign` makes them."""
        cls.n += 1
        d = cls.ca
        conf = ["[ ca ]", "default_ca = d", "[ d ]", "database = index.txt", "new_certs_dir = .",
                "serial = serial", "default_md = sha256", "policy = p", "unique_subject = no",
                "[ p ]", "commonName = supplied", "[ ext ]"] + [f"{k} = {v}" for k, v in ext.items()]
        (d / "ca.cnf").write_text("\n".join(conf) + "\n")
        (d / "index.txt").write_text("")
        (d / "serial").write_text("%02X\n" % cls.n)
        name = f"s{cls.n}"
        args = ["-newkey", key] if not key.startswith("ec:") else ["-newkey", "ec", "-pkeyopt",
                                                                      "ec_paramgen_curve:" + key[3:]]
        subprocess.run(["openssl", "req", *args, "-nodes", "-subj", "/CN=millwright", "-keyout",
                        f"{name}.key", "-out", f"{name}.csr"], cwd=d, check=True, capture_output=True)
        cmd = ["openssl", "ca", "-batch", "-config", "ca.cnf", "-selfsign", "-keyfile", f"{name}.key",
               "-in", f"{name}.csr", "-out", f"{name}.pem", "-startdate", dates[0], "-enddate", dates[1],
               "-notext"]
        if ext:
            cmd += ["-extensions", "ext"]
        subprocess.run(cmd, cwd=d, check=True, capture_output=True)
        return d / f"{name}.pem", d / f"{name}.key"

    def setUp(self):
        if self.python is None:
            self.fail("needs Python 3.14, the version the port reproduces: set MW_PYTHON314")
        self.mw = Path(tempfile.mkdtemp(dir=self.root))
        os.chmod(self.mw, 0o700)
        self.home = self.mw / "mw"
        self.home.mkdir(mode=0o700)
        self.client = self.mw / "client"
        p = subprocess.run([BIN, "gateway", "identity", "--home", str(self.client)], capture_output=True,
                           env=dict(PATH=self.path, HOME=str(self.mw), MW_ENGINE="python"), timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.config = self.client / "remote.json"
        self.client_ca = self.mw / "client-ca.pem"  # The stand-in's copy: cases change the client's.
        shutil.copyfile(self.client / "client.pem", self.client_ca)

    def fallbacks(self):
        path = self.mw / "mw.engine-fallbacks.jsonl"
        return [json.loads(line)["op"] for line in path.read_text().splitlines()] if path.exists() else []

    def write_config(self, pin, live, **change):
        config = dict(kind="mtls", address="127.0.0.1", port=live, subject="laptop",
                      certificate=Path(pin).read_text())
        config.update(change)
        config = {k: v for k, v in config.items() if v is not None}
        self.config.write_text(json.dumps(config))
        self.config.chmod(0o600)

    def side(self, engine, argv, served, pinned, replies, stdin, tls12, change):
        cert, key = served
        stand = Stand(cert, key, replies, self.client_ca, tls12)
        try:
            self.write_config(pinned or cert, stand.port, **change)
            env = dict(PATH=self.path, HOME=str(self.mw), MW_HOME=str(self.home))
            if engine == "python":
                env["MW_ENGINE"] = "python"
            args = [str(a).replace("CONFIG", str(self.config)) for a in argv]
            p = subprocess.run([BIN, "gateway", *args], input=stdin, capture_output=True, env=env, timeout=120)
        finally:
            stand.close()
        return p, stand.seen

    def case(self, *argv, served=None, pinned=None, replies=(), stdin=b"", tls12=False, declined=False,
             **change):
        served = served or self.good
        before = len(self.fallbacks())
        (py, py_seen), (rs, rs_seen) = (self.side(e, argv, served, pinned, replies, stdin, tls12, change)
                                        for e in ("python", "rust"))
        self.assertEqual((rs.returncode, rs.stdout), (py.returncode, py.stdout), (argv, change, py.stderr, rs.stderr))
        self.assertEqual(rs.stderr, py.stderr, argv)
        self.assertEqual(rs_seen, py_seen, (argv, change))
        self.assertEqual(self.fallbacks()[before:], ["gateway"] if declined else [], (argv, change))
        return py.stdout.decode(), py_seen

    @classmethod
    def good_cert(cls):
        if not hasattr(cls, "_good"):
            cls._good = cls.cert()
        return cls._good

    @property
    def good(self):
        return self.good_cert()

    def test_exchange(self):
        ok_list = b'{"ok":true,"result":[{"operation":"views.read","fields":["views"]}]}\n'
        ok_call = b'{"ok": true, "result": {"views": 12345678901234567890, "z": -0.0, "n": "caf\\u00e9"}}\n'
        out, seen = self.case("list", "--remote", "CONFIG", replies=[ok_list])
        self.assertIn('"views.read"', out)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], b'{"request":{"op":"list"},"subject":"laptop"}\n')
        self.assertIsNotNone(seen[0][1])
        self.case("call", "--operation", "views.read", "--remote=CONFIG", replies=[ok_call])
        self.case("call", "--operation", "v\u00e9ws \u2603", "--remote", "CONFIG", replies=[ok_call])
        for reply in (b'{"ok":false,"reason":"gateway_denied"}\n', b'{"ok":false,"reason":"x"}\n',
                      b'{"ok":true,"result":{"a":1,"a":2}}\n', b'{"ok":true}\n', b"[1]\n", b"not json\n",
                      b'{"ok":true,"result":1}', b"", b'{"ok":true,"result":NaN}\n',
                      b'{"ok":true,"result":[' + b"1," * 40000 + b"1]}\n"):
            self.case("call", "--operation", "x", "--remote", "CONFIG", replies=[reply])

    def test_refused_servers(self):
        other = self.cert()
        # The gateway presents another certificate than the pinned one.
        out, seen = self.case("list", "--remote", "CONFIG", served=other, pinned=self.good[0])
        self.assertIn("gateway_unavailable", out)
        self.assertEqual(seen, ["no request"])
        # The pinned certificate names another address.
        wrong = self.cert(dict(GOOD, subjectAltName="IP:127.0.0.2"))
        self.assertIn("gateway_unavailable", self.case("list", "--remote", "CONFIG", served=wrong)[0])
        # No address at all.
        bare = self.cert({k: v for k, v in GOOD.items() if k != "subjectAltName"})
        self.case("list", "--remote", "CONFIG", served=bare)
        # Expired, and not yet valid.
        expired = self.cert(dates=("20200101000000Z", "20200102000000Z"))
        out, seen = self.case("list", "--remote", "CONFIG", served=expired)
        self.assertIn("gateway_unavailable", out)
        self.assertEqual(seen, ["no request"])
        self.case("list", "--remote", "CONFIG", served=self.cert(dates=("20980101000000Z", "20990101000000Z")))
        # TLS 1.2 only.
        self.case("list", "--remote", "CONFIG", tls12=True)
        # Other supported keys.
        for key in ("ec:prime256v1", "ec:secp384r1", "rsa:4096"):
            self.case("list", "--remote", "CONFIG", served=self.cert(key=key), replies=[b'{"ok":true,"result":1}\n'])

    def test_client_files(self):
        reply = [b'{"ok":true,"result":1}\n']
        for change in (dict(address="8.8.8.8"), dict(address="127.0.0.01"), dict(port=0), dict(extra=1),
                       dict(kind="x"), dict(subject="../x"), dict(subject=None), dict(certificate="x")):
            self.case("list", "--remote", "CONFIG", replies=reply, **change)
        self.case("list", "--remote", str(self.mw / "missing.json"))
        self.case("list", "--remote", "client/remote.json")
        self.case("list", "--remote", "")
        os.chmod(self.client, 0o750)
        self.case("list", "--remote", "CONFIG", replies=reply)
        os.chmod(self.client, 0o700)
        (self.client / "client.key").chmod(0o640)
        self.case("list", "--remote", "CONFIG", replies=reply)
        (self.client / "client.key").chmod(0o600)
        # A key that is not the certificate's.
        pem = (self.client / "client.pem").read_bytes()
        _, other_key = self.cert()
        key = (self.client / "client.key").read_bytes()
        (self.client / "client.key").write_bytes(Path(other_key).read_bytes())
        self.case("list", "--remote", "CONFIG", replies=reply)
        (self.client / "client.key").write_bytes(key)
        (self.client / "client.pem").write_bytes(b"")
        self.case("list", "--remote", "CONFIG", replies=reply)
        (self.client / "client.pem").write_bytes(pem)

    def test_declined(self):
        reply = [b'{"ok":true,"result":1}\n']
        # Certificates OpenSSL's server-purpose check weighs and the pinned check does not.
        for ext in (dict(GOOD, keyUsage="digitalSignature"), dict(GOOD, basicConstraints="critical,CA:TRUE"),
                    dict(GOOD, extendedKeyUsage="clientAuth"), dict(GOOD, nsCertType="server"),
                    dict(GOOD, subjectKeyIdentifier="hash", authorityKeyIdentifier="keyid")):
            served = self.cert(ext)
            unchanged = "subjectKeyIdentifier" in ext
            self.case("list", "--remote", "CONFIG", served=served, replies=reply, declined=not unchanged)
        self.case("list", "--remote", "CONFIG", served=self.cert(key="ec:secp521r1"), replies=reply, declined=True)
        # A job client, and an encrypted client key.
        self.case("list", "--remote", "CONFIG", kind="github", audience="x", declined=True)
        key = (self.client / "client.key").read_bytes()
        subprocess.run(["openssl", "pkcs8", "-topk8", "-v2", "aes-256-cbc", "-passout", "pass:", "-in",
                        str(self.client / "client.key"), "-out", str(self.client / "enc.key")], check=True,
                       capture_output=True)
        (self.client / "client.key").write_bytes((self.client / "enc.key").read_bytes())
        (self.client / "enc.key").unlink()
        self.case("list", "--remote", "CONFIG", replies=reply, declined=True)
        (self.client / "client.key").write_bytes(key)
        stdin = b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
        self.case("mcp", "--remote", "CONFIG", served=self.cert(dict(GOOD, keyUsage="digitalSignature")),
                  stdin=stdin, declined=True)

    def test_mcp(self):
        def lines(*messages):
            return b"".join(json.dumps(m).encode() + b"\n" for m in messages)
        init = dict(jsonrpc="2.0", id=1, method="initialize",
                    params=dict(protocolVersion="2025-06-18", capabilities={}, clientInfo=dict(name="t")))
        call = lambda i, **a: dict(jsonrpc="2.0", id=i, method="tools/call",
                                   params=dict(name="gateway_call", arguments=a))
        stdin = lines(init, dict(jsonrpc="2.0", method="notifications/initialized"),
                      dict(jsonrpc="2.0", id=2, method="tools/list"),
                      dict(jsonrpc="2.0", id=3, method="tools/call", params=dict(name="gateway_list", arguments={})),
                      call(4, operation="views.read"), call(5, operation="x"), call(6, operation="\ud800"))
        replies = [b'{"ok":true,"result":[]}\n', b'{"ok":true,"result":{"v":1.5}}\n',
                   b'{"ok":false,"reason":"gateway_denied"}\n', b'{"ok":true,"result":2}\n']
        out, seen = self.case("mcp", "--remote", "CONFIG", replies=replies, stdin=stdin)
        self.assertIn("gateway_denied", out)
        self.assertEqual(len(seen), 4)
        self.case("mcp", "--remote", "CONFIG", served=self.cert(), pinned=self.good[0], stdin=stdin)


if __name__ == "__main__":
    unittest.main()
