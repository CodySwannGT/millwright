"""Local serving boundary for the disposable product, independent of the CI account."""

import base64
import http.server
import os
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.resolve()))
from core import Context, canonical, digest, now, require
from delivery import feed, production
from delivery_checks import response


def select(c, session):
    require(session["enabled"] and session["expires"] > now(), "expired")
    project = session["project"]
    policy = c.need("project", project)["policy"]
    deploy = c.need("deployment", project)
    active = deploy.get("active")
    if deploy.get("pending"):
        pending = c.need("release", deploy["pending"])
        if pending["state"] == "canary" and pending["flag"]["expires"] > now():
            pilots = policy.get("pilot_subjects")
            selected = (
                session["subject"] in pilots
                if pilots is not None
                else int(digest([c.instance, project, session["subject"]])[:8], 16) % 100
                < pending["exposure"]
            )
            if selected:
                active = pending["id"]
    require(active, "no_release")
    r = c.need("release", active)
    require(r["state"] in ("active", "canary"), "not_serving")
    require(production(c, r) == r["receipt"], "wrong_target")
    return r, policy.get("audiences", {}).get(session["subject"], "public")


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        origin = "127.0.0.1:" + str(self.server.server_port)
        if self.headers.get("Host") != origin or not secrets.compare_digest(
            self.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()
        ):
            return self.send_error(403)
        if self.path not in ("/", "/health", "/index.html", "/millwright.js", "/notes.json"):
            return self.send_error(404)
        c = None
        try:
            c = Context(Path(os.environ["MW_HOME"]), session_id)
            s = c.need("gateway", session_id)
            require(s["token_hash"] == digest(token), "stale_gateway")
            release, audience = select(c, s)
            if self.path == "/notes.json":
                data = canonical(
                    dict(schema=1, history=feed(c, s["project"], audience, release["id"]))
                ).encode()
                mime = "application/json"
            else:
                reply = response(release["container"], self.path)
                require(reply["status"] == 200, "unhealthy")
                data = base64.b64decode(reply["content"])
                mime = {"/millwright.js": "application/javascript", "/health": "application/json"}.get(
                    self.path, "text/html"
                )
            require(now() < s["expires"], "expired")
            c.event(
                "served",
                session_id,
                dict(
                    release=release["id"], status=200, project=s["project"], path=self.path, bytes=len(data)
                ),
            )
            c.unlock()
        except Exception:
            return self.send_error(503)
        finally:
            if c:
                c.db.close()
                if hasattr(c, "_writer_lock"):
                    c._writer_lock.close()
        self.send_response(200)
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Millwright-Version", release["manifest"]["version"])
        self.send_header("X-Millwright-Release", release["id"])
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    session_id, expires = sys.argv[1:]
    token = input().strip()
    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 1
        print(server.server_port, flush=True)
        sys.stdout.close()
        while now() < int(expires) and (Path(os.environ["MW_HOME"]) / "state.db").exists():
            server.handle_request()
