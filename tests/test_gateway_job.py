"""Exercise the unmodified Actions job through HTTPS and a real TLS 1.3 gateway on loopback."""

import http.server
import json
import os
import socketserver
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from helper import ROOT

CLIENT = ROOT / "examples/gateway/github.cjs"
HOST = "10.6.7.8"
ISSUER = "local.actions.githubusercontent.com"
URL = f"https://{ISSUER}/token?api-version=2"
AUDIENCE = "urn:millwright:reader"
BEARER = "synthetic-test-bearer"


def certificate(base, name, san):
    key, crt = base / (name + ".key"), base / (name + ".crt")
    subprocess.run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-x509", "-nodes", "-days", "1",
                    "-subj", "/CN=test", "-addext", "subjectAltName=" + san, "-addext",
                    "basicConstraints=critical,CA:FALSE", "-addext", "extendedKeyUsage=serverAuth",
                    "-keyout", key, "-out", crt], check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(crt, key)
    return context, crt


class Job(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = base = Path(temp.name)
        token_context, token_cert = certificate(base, "issuer", "DNS:" + ISSUER)
        self.gateway_context, leaf = certificate(base, "leaf", "IP:" + HOST)
        self.requests, self.calls = [], []
        self.redirect, self.oversize, self.response = False, False, None
        case = self

        class Issuer(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                case.requests.append((self.path, self.headers["Authorization"]))
                self.send_response(302 if case.redirect else 200)
                if case.redirect:
                    self.send_header("Location", "https://" + ISSUER + "/next")
                self.end_headers()
                value = "signed.example.token" + str(len(case.requests))
                self.wfile.write(json.dumps(dict(value=value, extra="x"*66000 if case.oversize else "")).encode())

        class Gateway(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline(65537)
                if not line:
                    return
                data = json.loads(line)
                case.calls.append((self.connection.version(), data))
                if case.response is None:
                    out = dict(operation="counts", fields=dict(total=17))
                    if data["request"]["op"] == "list":
                        out = [dict(operation="counts", fields=["total"])]
                    raw = json.dumps(dict(ok=True, result=out)).encode() + b"\n"
                else:
                    raw = case.response
                self.wfile.write(raw[:7])
                self.wfile.write(raw[7:])

        def start(server, context):
            server.socket = context.wrap_socket(server.socket, server_side=True)
            self.addCleanup(server.server_close)
            threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
            self.addCleanup(server.shutdown)
            return server.server_address[1]

        issuer = start(http.server.ThreadingHTTPServer(("127.0.0.1", 0), Issuer), token_context)
        gateway = start(socketserver.ThreadingTCPServer(("127.0.0.1", 0), Gateway), self.gateway_context)
        # Supply loopback TCP sockets. Leave hostname, peer verification and both TLS handshakes intact.
        (base / "route.cjs").write_text(f"""
const net = require('node:net')
const tls = require('node:tls')
const connect = tls.connect
tls.connect = (opts, ...rest) => {{
  const port = opts.host === '{ISSUER}' ? {issuer} : opts.host === '{HOST}' ? {gateway} : 0
  if (!port) throw Error('unexpected host')
  return connect({{...opts, socket: net.connect(port, '127.0.0.1')}}, ...rest)
}}
""")
        self.env = dict(PATH=os.environ["PATH"], NODE_EXTRA_CA_CERTS=str(token_cert),
                        MW_GATEWAY_CERT=leaf.read_text(), MW_GATEWAY_ADDRESS=HOST, MW_GATEWAY_SUBJECT="probe",
                        MW_GATEWAY_AUDIENCE=AUDIENCE, ACTIONS_ID_TOKEN_REQUEST_URL=URL,
                        ACTIONS_ID_TOKEN_REQUEST_TOKEN=BEARER)

    def job(self, *args, fail=False, inline=False, **env):
        p = subprocess.run(["node", "--require", "./route.cjs", "-" if inline else CLIENT, *args],
                           cwd=self.base, input=CLIENT.read_text() if inline else None,
                           env=dict(self.env, **env), text=True, capture_output=True, timeout=7)
        for secret in (BEARER, "signed.example", "Authorization", "sensitive"):
            self.assertNotIn(secret, p.stdout+p.stderr)
        if fail:
            self.assertNotEqual(p.returncode, 0)
            self.assertFalse(p.stdout)
            self.assertEqual(p.stderr, "Gateway request failed.\n")
            return
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_call_list_and_fresh_tokens(self):
        self.assertEqual(self.job("counts", inline=True), dict(ok=True, result=dict(operation="counts", fields={"total": 17})))
        self.assertEqual(self.job(MW_GATEWAY_PORT="9443"), dict(ok=True, result=[dict(operation="counts", fields=["total"])]))
        self.assertEqual(len(self.requests), 2)
        for path, auth in self.requests:
            self.assertEqual(auth, "Bearer " + BEARER)
            self.assertEqual(parse_qs(urlsplit(path).query), {"audience": [AUDIENCE], "api-version": ["2"]})
        self.assertEqual(self.calls, [
            ("TLSv1.3", dict(subject="probe", token="signed.example.token1", request=dict(op="call", operation="counts"))),
            ("TLSv1.3", dict(subject="probe", token="signed.example.token2", request=dict(op="list")))])

    def test_preflight_and_issuer_boundary(self):
        for key, value in (("MW_GATEWAY_ADDRESS", "127.0.0.1"), ("MW_GATEWAY_ADDRESS", "10.6.7.9"),
                           ("MW_GATEWAY_CERT", self.env["MW_GATEWAY_CERT"]*2), ("MW_GATEWAY_PORT", "65536"),
                           ("ACTIONS_ID_TOKEN_REQUEST_URL", URL + "&AUDIENCE=wrong"),
                           ("ACTIONS_ID_TOKEN_REQUEST_URL", URL.replace("https:", "http:")),
                           ("ACTIONS_ID_TOKEN_REQUEST_URL", "https://spoofactions.githubusercontent.com/x"),
                           ("ACTIONS_ID_TOKEN_REQUEST_URL", URL.replace(ISSUER, ISSUER + ".example"))):
            self.job(fail=True, **{key: value})
        self.job("../counts", fail=True)
        self.assertFalse(self.requests + self.calls)
        self.redirect = True
        self.job(fail=True)
        self.assertEqual(len(self.requests), 1)
        self.redirect, self.oversize = False, True
        self.job(fail=True)
        self.assertFalse(self.calls)

    def test_tls_and_output_boundary(self):
        _, other = certificate(self.base, "alternate", "IP:" + HOST)
        self.job(fail=True, MW_GATEWAY_CERT=other.read_text())
        self.gateway_context.maximum_version = ssl.TLSVersion.TLSv1_2
        self.job(fail=True)
        self.assertFalse(self.calls)
        self.gateway_context.maximum_version = ssl.TLSVersion.MAXIMUM_SUPPORTED
        for raw in (b'{"ok":false,"reason":"sensitive"}\n', b'x'*65537, b'{"ok":true,"result":[]}',
                    b'{"ok":true,"result":{"operation":"counts","fields":{"echo":"signed.example.token6"}}}\n',
                    b'{"ok":true,"result":{"operation":"counts","fields":{},"headers":"sensitive"}}\n'):
            self.response = raw
            self.job("counts", fail=True)
        self.assertEqual(len(self.calls), 5)
