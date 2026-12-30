"""A fake provider on 127.0.0.1 for the signals transport tests. Synthetic responses only.

Usage: provider.py LOG [IDLE]. Prints the port, then serves until stdin closes, or with IDLE until
no request has come for IDLE seconds. Each request is appended to LOG as one JSON line: method,
path, lower-cased headers and the body in hex. Under /c/<case>/ the response is the scripted case;
elsewhere it is a provider-shaped answer to the API path (see `api`).
"""
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

LOG = sys.argv[1]
BIG = 4 << 20


def respond(case):
    """(status, headers, body, declared length or None)."""
    j = lambda v: json.dumps(v).encode()
    return {
        "ok": (200, {}, j({"a": 1, "b": [True, None, 1.5, "\u00e9"]}), None),
        "empty": (200, {}, b"", None),
        "list": (200, {}, j([1, 2]), None),
        "errors": (200, {}, j({"errors": [{"message": "no"}]}), None),
        "errors_empty": (200, {}, j({"errors": [], "data": 1}), None),
        "ok_false": (200, {}, j({"ok": False}), None),
        "ok_zero": (200, {}, j({"ok": 0}), None),
        "created": (201, {}, j({"id": 5}), None),
        "no_content": (204, {}, b"", None),
        "accepted_text": (202, {}, b"queued", None),
        "not_found": (404, {}, j({"message": "x"}), None),
        "server": (500, {}, b"boom", None),
        "rate_seconds": (429, {"Retry-After": "120"}, b"", None),
        "rate_zero": (429, {"Retry-After": "0"}, b"", None),
        "rate_date": (429, {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}, b"", None),
        "rate_naive": (429, {"Retry-After": "21 Oct 2015 07:28:00"}, b"", None),
        "rate_garbage": (429, {"Retry-After": "soon"}, b"", None),
        "rate_none": (429, {}, b"", None),
        "rate_spaces": (429, {"Retry-After": "\t120 "}, b"", None),
        "rate_huge": (429, {"Retry-After": "123456789012"}, b"", None),
        "redirect": (302, {"Location": "https://elsewhere.example/x"}, b"", None),
        "redirect_relative": (301, {"Location": "/other"}, b"", None),
        "redirect_mailto": (303, {"Location": "mailto:a@b.example"}, b"", None),
        "redirect_none": (307, {}, b"", None),
        "redirect_bad": (308, {"Location": "http://[::1/x"}, b"", None),
        "redirect_uri": (302, {"URI": "https://elsewhere.example/"}, b"", None),
        "not_modified": (304, {}, b"", None),
        "multiple": (300, {"Location": "https://elsewhere.example/"}, b"", None),
        "oversize": (200, {}, b"[" + b" " * (BIG - 1) + b"]", None),
        "limit": (200, {}, b"[" + b" " * (BIG - 2) + b"]", None),
        "bad_json": (200, {}, b"{", None),
        "bom": (200, {}, b"\xef\xbb\xbf" + j({"a": 1}), None),
        "latin": (200, {}, b"\"\xff\"", None),
        "truncated": (200, {}, b"[1, 2", 100),
        "string": (200, {}, j("text"), None),
    }[case]


ISSUES = [
    dict(number=1, state="open", updated_at="2026-01-01T00:00:00Z", title="One", body="b", labels=[]),
    dict(number=2, state="closed", updated_at="2026-01-02T00:00:00Z", title="Two  spaced", body=None,
         labels=[dict(name="Bug")]),
    dict(number=3, state="open", pull_request={}, updated_at="x", title="PR", labels=[]),
]


def api(method, path, body):
    """(status, headers, body, declared length or None) for a provider API path."""
    j = lambda v: (200, {}, json.dumps(v).encode(), None)
    text = body.decode("utf-8", "replace")
    for word, answer in (
        ("please-429", (429, {"Retry-After": "30"}, b"", None)),
        ("please-401", (401, {}, b"", None)),
        ("please-500", (500, {}, b"", None)),
        ("please-empty", j({})),
        ("please-bad", (200, {}, b"{", None)),
        ("please-redirect", (302, {"Location": "https://elsewhere.example/"}, b"", None)),
    ):
        if word in text:
            return answer
    route = path.split("?")[0]
    if route == "/api/auth.test":
        return j(dict(ok=True, team="T"))
    if route == "/api/chat.postMessage":
        return j(dict(ok=True, ts="1700000000.000100", channel="C1"))
    if route.startswith("/teams/"):
        return j(dict(id="m1") if method == "POST" else dict(id="C1", displayName="general"))
    if route.endswith("/getMe"):
        return j(dict(ok=True, result=dict(id=1, is_bot=True)))
    if route.endswith("/sendMessage"):
        return j(dict(ok=True, result=dict(message_id=5)))
    if route == "/repos/octo/widgets/issues":
        return j(ISSUES) if method == "GET" else (201, {}, json.dumps(dict(number=9, id=99)).encode(), None)
    if route.startswith("/repos/octo/empty/issues"):
        return j([])
    if route.startswith("/repos/octo/odd/issues"):
        return j(dict(message="not a list"))
    if route.endswith("/check-runs"):
        return j(dict(id=5))
    if route.endswith("/pulls"):
        return j(dict(number=3, id=33))
    if route.endswith("/reviews"):
        return j(dict(id=44))
    if route.endswith("/deployments"):
        return j(dict(id=55))
    if route.endswith("/dispatches"):
        return (204, {}, b"", None)
    if route == "/graphql":
        if "issueCreate" in text:
            return j(dict(data=dict(issueCreate=dict(success=True, issue=dict(id="lin-1")))))
        node = dict(id="L1", title="Linear one", description=None, updatedAt="2026-01-01T00:00:00Z",
                    priority=2, state=dict(type="started"))
        return j(dict(data=dict(team=dict(issues=dict(nodes=[node], pageInfo=dict(hasNextPage=False,
                                                                                   endCursor=None))))))
    if route == "/rest/api/3/search/jql":
        fields = dict(summary="Jira one", updated="2026-01-01T00:00:00.000+0000",
                      status=dict(statusCategory=dict(key="indeterminate")), priority=dict(id="3"),
                      description=dict(type="doc"))
        return j(dict(issues=[dict(key="PROJ-1", fields=fields)], isLast=True))
    if route == "/rest/api/3/issue":
        return (201, {}, json.dumps(dict(id="100", key="PROJ-2")).encode(), None)
    return (404, {}, b"", None)


LAST = [time.monotonic()]


class Handler(BaseHTTPRequestHandler):
    def handle_one(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        entry = dict(method=self.command, path=self.path,
                     headers=sorted([k.lower(), v] for k, v in self.headers.items()), body=body.hex())
        with open(LOG, "a") as f:
            f.write(json.dumps(entry) + "\n")
        LAST[0] = time.monotonic()
        parts = self.path.split("/")
        if len(parts) > 2 and parts[1] == "c":
            status, headers, data, declared = respond(parts[2].split("?")[0])
        else:
            status, headers, data, declared = api(self.command, self.path, body)
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(declared if declared is not None else len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = handle_one

    def log_message(self, *args):
        pass


server = HTTPServer(("127.0.0.1", 0), Handler)
print(server.server_port, flush=True)
threading.Thread(target=server.serve_forever, daemon=True).start()
if len(sys.argv) > 2:
    idle = float(sys.argv[2])
    while time.monotonic() - LAST[0] < idle:
        time.sleep(1)
else:
    sys.stdin.read()
server.shutdown()
