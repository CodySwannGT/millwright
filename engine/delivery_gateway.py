"""Local serving boundary for the disposable product, independent of the CI account."""

import base64
import http.server
import json
import os
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.resolve()))
from core import Context, canonical, digest, now, require
from delivery import feed, production
from delivery_checks import cmd, response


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
            bucket = int(digest([c.instance, project, session["subject"]])[:8], 16) % 100
            selected = pilots is None or session["subject"] in pilots
            if pilots is None or pending["manifest"].get("rollout"):
                # With a rollout limit, named pilots can only narrow the eligible cohort.
                selected = selected and bucket < pending["exposure"]
            if selected and not pending.get("restoring"):
                active = pending["id"]
    require(active, "no_release")
    r = c.need("release", active)
    require(r["state"] in ("active", "canary") and not r.get("restoring"), "not_serving")
    require(production(c, r) == r["receipt"], "wrong_target")
    entitlement = c.get("entitlement", digest([r["id"], session["subject"]]), {})
    return r, entitlement.get("audience", policy.get("audiences", {}).get(session["subject"], "public"))


BOOKING = """
import json, sys, time, http.client
c=http.client.HTTPConnection("127.0.0.1",8025,timeout=3)
start=time.monotonic()
c.request("POST", "/api/booking", sys.stdin.buffer.read(), {"Content-Type":"application/json"})
r=c.getresponse()
if r.status != 200: raise ValueError("booking declined")
body=json.loads(r.read(8192))
print(json.dumps([body, (time.monotonic()-start)*1000]))
"""


def appointment(c, session, release, data):
    require(session.get("synthetic_booking") and release.get("container"), "denied")
    action = data["action"]
    require(action in ("status", "join", "offer", "accept", "decline"), "invalid_action")
    # Never forward a caller-selected identity. A pilot cannot write another
    # subject's synthetic booking or read notices for another cohort.
    ident = digest([c.instance, release["id"], session["subject"]])
    request = dict(id=ident[:32], action=action, slot=10)
    if "generation" in data:
        request["generation"] = data["generation"]
    _, payload = cmd("docker", "exec", "-i", release["container"], "/usr/local/bin/python3",
                     "-ISc", BOOKING, stdin=canonical(request).encode(), timeout=6)
    body, latency = json.loads(payload)
    prior = c.get("pilot_visit", ident, {})
    joined = prior.get("joined") or (action == "join" and body["waiting"] and body["slot"] == 14)
    offered = prior.get("offered") or (joined and action == "offer" and body["slot"] == 14
                                       and body["offer"] == 10)
    visit = dict(project=release["project"], release=release["id"], joined=bool(joined),
                 offered=bool(offered), latency_ms=max(prior.get("latency_ms", 0), latency))
    c.put("pilot_visit", ident, visit)
    if offered and action in ("accept", "decline") and not c.get("pilot_outcome", ident):
        correct = (not body["waiting"] and not body["offer"] and body["notices"] == 1
                   and body["attempts"] >= 2 and body["slot"] == (10 if action == "accept" else 14))
        c.put("pilot_outcome", ident, dict(visit, decision=action, correct=correct,
              duplicates=int(body["notices"] > 1), scope="local synthetic"))
    return canonical(body).encode()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.serve(False)

    def do_POST(self):
        self.serve(True)

    def serve(self, post):
        origin = "127.0.0.1:" + str(self.server.server_port)
        if self.headers.get("Host") != origin or not secrets.compare_digest(
            self.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()
        ):
            return self.send_error(403)
        if post:
            if self.path != "/api/booking":
                return self.send_error(404)
            try:
                self.connection.settimeout(5)
                size = int(self.headers.get("Content-Length", 0))
                if self.headers.get_content_type() != "application/json" or not 0 < size <= 4096:
                    return self.send_error(400)
                data = json.loads(self.rfile.read(size))
            except (ValueError, OSError):
                return self.send_error(400)
        elif self.path not in ("/", "/health", "/index.html", "/millwright.js", "/notes.json"):
            return self.send_error(404)
        c = None
        try:
            c = Context(Path(os.environ["MW_HOME"]), session_id)
            s = c.need("gateway", session_id)
            require(s["token_hash"] == digest(token), "stale_gateway")
            release, audience = select(c, s)
            if post:
                if not s.get("synthetic_booking"):
                    return self.send_error(403)
                data = appointment(c, s, release, data)
                mime = "application/json"
            elif self.path == "/notes.json":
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
