"""One GET-only disposable preview. The token is exchanged for a short-lived host cookie."""

import base64
import http.server
import os
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import delivery_checks as checks
from core import Context, Error, uid

env, generation, expires, grant = sys.argv[1:]
token = input().strip()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if time.time() >= int(expires) or self.headers.get("Host") != "127.0.0.1:" + str(
            self.server.server_port
        ):
            return self.send_error(403)
        # Keep a shared writer fence through the response. A previous host
        # cannot serve previews after custody moves to its replacement.
        try:
            c = Context(Path(os.environ["MW_HOME"]).resolve(), uid())
            try:
                if grant:
                    g = c.need("access", grant)
                    x = c.need("attempt", g["attempt"])
                    worker = c.need("worker", x["worker"])
                    if (not g["enabled"] or g["expires"] <= time.time() or not worker["enabled"]
                            or g["generation"] != worker["generation"]):
                        return self.send_error(403)
                e = c.need("environment", env)
            finally:
                c.db.close()
        except (Error, sqlite3.Error, OSError):
            return self.send_error(410)
        if e["state"] != "ready" or str(e["generation"]) != generation:
            return self.send_error(410)
        if self.path == "/" + token:
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Set-Cookie", "mw" + env + "=" + token + "; Path=/; HttpOnly; SameSite=Strict")
            self.end_headers()
            return
        if "mw" + env + "=" + token not in self.headers.get("Cookie", "").split("; "):
            return self.send_error(403)
        if self.path not in ("/", "/index.html", "/millwright.js", "/health"):
            return self.send_error(404)
        res = checks.response(e["container"], self.path)
        self.send_response(res["status"])
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'",
        )
        self.send_header(
            "Content-Type", "application/javascript" if self.path.endswith(".js") else "text/html"
        )
        self.end_headers()
        self.wfile.write(base64.b64decode(res["content"]))


server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
server.timeout = 1
print(server.server_port, flush=True)
while time.time() < int(expires):
    server.handle_request()
