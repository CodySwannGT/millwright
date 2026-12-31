"""Run: python3 -I -B vectors/delivery_transport.py ../../engine > vectors/delivery_transport.json

Outcomes of delivery_transport.deliver's receipt request against canned raw HTTP replies."""
import hashlib, hmac, json, socket, sys, threading, urllib.error, urllib.request
sys.path.insert(0, sys.argv[1])
from core import Error, digest, require
from ops import NoRedirect

token = b"tok"
effect = "e" * 64
payload = b'{"a":1}'

def mac(message):
    return hmac.new(token, message.encode(), hashlib.sha256).hexdigest()

def receipt(body, path, sig=None, status="200 OK", extra=""):
    sig = mac("RECEIPT\n" + path + "\n" + digest(body)) if sig is None else sig
    head = f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\nX-Signature: {sig}\r\n{extra}Connection: close\r\n\r\n"
    return head.encode("latin-1") + body

def scenarios(path):
    good = json.dumps({"id": effect, "input": digest(payload), "state": "passed", "log": "x"}).encode()
    return [
        ("good", "GET", receipt(good, path)),
        ("good_put", "PUT", receipt(good, path)),
        ("missing_get", "GET", b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"),
        ("missing_put", "PUT", b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"),
        ("server_error", "GET", b"HTTP/1.1 500 Oops\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"),
        ("bad_signature", "GET", receipt(good, path, sig="0" * 64)),
        ("no_signature", "GET", b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"),
        ("latin_signature", "GET", receipt(good, path, sig="\xe9")),
        ("not_json", "GET", receipt(b"nope", path)),
        ("list", "GET", receipt(b"[1]", path)),
        ("no_input", "GET", receipt(b'{"id": "x"}', path)),
        ("stale", "GET", receipt(json.dumps({"id": "other", "input": digest(payload)}).encode(), path)),
        ("redirect", "GET", b"HTTP/1.1 302 Found\r\nLocation: http://elsewhere/x\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"),
        ("redirect_relative", "GET", b"HTTP/1.1 307 Temp\r\nLocation: /x\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"),
        ("redirect_mailto", "GET", b"HTTP/1.1 301 Moved\r\nLocation: mailto:x\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"),
        ("redirect_nowhere", "GET", b"HTTP/1.1 302 Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"),
        ("not_modified", "GET", b"HTTP/1.1 304 Not Modified\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"),
        ("created", "PUT", receipt(good, path, status="201 Created")),
    ]

def serve(reply, seen):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(1)
    def run():
        conn, _ = s.accept()
        data = b""
        while b"\r\n\r\n" not in data:
            data += conn.recv(65536)
        head, _, body = data.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n")[1:]:
            k, _, v = line.partition(b":")
            if k.strip().lower() == b"content-length":
                length = int(v)
        while len(body) < length:
            body += conn.recv(65536)
        seen.append((head, body))
        conn.sendall(reply); conn.close(); s.close()
    threading.Thread(target=run, daemon=True).start()
    return s.getsockname()[1]

def request(origin, path, method, data=b""):
    req = urllib.request.Request(origin + path, data=data or None, method=method, headers={
        "Content-Type": "application/json", "Idempotency-Key": effect,
        "X-Signature": mac(method + "\n" + path + "\n" + digest(data))})
    try:
        with urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({})).open(req, timeout=5) as response:
            reply = response.read(65536)
            signature = mac("RECEIPT\n" + path + "\n" + digest(reply))
            require(hmac.compare_digest(response.headers.get("X-Signature", ""), signature), "bad_receipt")
            observed = json.loads(reply)
            require(observed["input"] == digest(payload) and observed["id"] == effect, "stale_receipt")
            return observed
    except urllib.error.HTTPError as e:
        e.close()
        if method == "GET" and e.code == 404:
            return None
        raise

out = {}
path = "/checks/" + effect
for name, method, reply in scenarios(path):
    seen = []
    port = serve(reply, seen)
    try:
        r = request(f"http://127.0.0.1:{port}", path, method, payload if method == "PUT" else b"")
        outcome = "none" if r is None else "ok:" + json.dumps(r, sort_keys=True)
    except Error as e:
        outcome = "error:" + e.code
    except Exception as e:
        outcome = "raise:" + type(e).__name__
    head = seen[0][0].decode("latin-1").split("\r\n") if seen else []
    out[name] = dict(outcome=outcome, request=head[0] if head else None,
                     signature=next((l.split(": ", 1)[1] for l in head if l.lower().startswith("x-signature")), None),
                     body=seen[0][1].decode() if seen else None,
                     reply=reply.decode("latin-1"), method=method)
# A refused connection.
s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
try:
    request(f"http://127.0.0.1:{port}", path, "GET")
except Exception as e:
    out["refused"] = dict(outcome="raise:" + type(e).__name__, method="GET", reply=None, port=port)
print(json.dumps(out, indent=1, sort_keys=True))
