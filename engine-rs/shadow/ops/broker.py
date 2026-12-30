"""A synthetic credential broker on 127.0.0.1 for credentials.jsonl. Serves for five minutes or
until asked to quit. Started by credentials.seed.py only."""
import http.server
import time

PORT = 48731
TOKEN = "Bearer synthetic-broker-token"
LARGE = bytes(range(256)) * 6144  # 1.5 MiB: the broker digests only the first MiB.


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", headers=()):
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def do_GET(self):
        if self.path == "/quit":
            self.reply(200, b"bye")
            raise SystemExit
        if self.headers.get("Authorization") != TOKEN:
            return self.reply(401, b"unauthorized")
        routes = {
            "/ok": (200, b"synthetic broker body\n", ()),
            "/large": (200, LARGE, ()),
            "/redirect": (302, b"", (("Location", "/ok"),)),
            "/redirect-abs": (301, b"", (("Location", f"http://127.0.0.1:{PORT}/ok"),)),
            "/redirect-js": (302, b"", (("Location", "javascript:alert(1)"),)),
            "/redirect-none": (302, b"", ()),
            "/redirect-bracket": (307, b"", (("Location", "http://[::1/ok"),)),
            "/redirect-latin": (308, b"", (("Location", "\xe9t\xe9:x"),)),
            "/teapot": (418, b"short and stout", ()),
        }
        self.reply(*routes.get(self.path, (404, b"missing", ())))


for _ in range(100):
    try:
        server = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
        break
    except OSError:
        time.sleep(0.1)
server.timeout = 1
end = time.time() + 300
while time.time() < end:
    server.handle_request()
