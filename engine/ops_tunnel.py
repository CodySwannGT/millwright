"""Laptop loopback adapter. One ephemeral web service, never an unrestricted forward."""

import http.server
import json
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path


def destination(answer):
    target = answer["url"]
    match = re.fullmatch(r"http://127[.]0[.]0[.]1:([0-9]{1,5})/([a-f0-9]{32})", target)
    if not match or not 1024 <= int(match[1]) <= 65535 or not time.time() < answer["expires"] <= time.time() + 905:
        raise ValueError("invalid host preview reply")
    return int(match[1]), match[2]


def serve(alias, answer):
    port, token = destination(answer)
    if not re.fullmatch(r"[a-zA-Z0-9_.@][a-zA-Z0-9_.@-]*", alias):
        raise ValueError("invalid alias")
    expiry = answer["expires"]
    cookie = "mw" + secrets.token_hex(16) + "=" + secrets.token_hex(32)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def do_GET(self):
            if self.headers.get("Host") != "127.0.0.1:" + str(self.server.server_port) or time.time() >= expiry:
                return self.send_error(403)
            if self.path == "/" + token:
                self.send_response(303)
                self.send_header("Location", "/")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Set-Cookie", cookie + "; Path=/; HttpOnly; SameSite=Strict")
                self.end_headers()
                return
            if cookie not in self.headers.get("Cookie", "").split("; "):
                return self.send_error(403)
            if self.path not in ("/", "/index.html", "/millwright.js", "/health"):
                return self.send_error(404)
            # Resolve only this loopback destination using a fresh SSH channel per GET.
            # Do not forward browser headers, other cookies or URL parameters.
            req = (f"GET {self.path} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\n"
                   f"Cookie: {answer['cookie']}\r\nConnection: close\r\n\r\n").encode()
            try:
                data = subprocess.run(
                    ["ssh","-T","-oBatchMode=yes","-oStrictHostKeyChecking=yes",
                     "-oClearAllForwardings=yes","-W",f"127.0.0.1:{port}",alias],
                    input=req, capture_output=True, timeout=min(15,max(1,expiry-time.time())), check=True,
                ).stdout
            except (OSError, subprocess.SubprocessError):
                return self.send_error(502)
            if not data.startswith(b"HTTP/1.") or time.time() >= expiry:
                return self.send_error(410)
            self.wfile.write(data)

    with http.server.ThreadingHTTPServer(("127.0.0.1",0), Handler) as server:
        print(server.server_port,flush=True)
        server.timeout = 1
        while time.time() < expiry:
            server.handle_request()


def start(alias, answer):
    _, token = destination(answer)
    # Exchange the host-side capability once before exposing a laptop URL.
    port, _ = destination(answer)
    req = f"GET /{token} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode()
    reply = subprocess.run(
        ["ssh","-T","-oBatchMode=yes","-oStrictHostKeyChecking=yes",
         "-oClearAllForwardings=yes","-W",f"127.0.0.1:{port}",alias],
        input=req, capture_output=True, timeout=15,check=True,
    ).stdout
    match = re.search(rb"(?im)^Set-Cookie: (mw[a-z0-9_.-]+=" + token.encode() + rb");",reply)
    if not match:
        raise ValueError("host did not authorize preview")
    process = subprocess.Popen([sys.executable,"-IB",str(Path(__file__).resolve()),alias,"serve"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                               text=True,start_new_session=True)
    process.stdin.write(json.dumps(dict(answer,cookie=match[1].decode()))+"\n")
    process.stdin.close()
    local = int(process.stdout.readline())
    return dict(answer,url=f"http://127.0.0.1:{local}/{token}")


if __name__ == "__main__":
    if sys.argv[2] == "serve":
        serve(sys.argv[1],json.load(sys.stdin))
    else:
        print(json.dumps(start(sys.argv[1],json.load(sys.stdin))))
