"""A fake operator gateway on 127.0.0.1 for gateway.jsonl: the controller's mTLS exchange, with
replies scripted by the binding's operation. Synthetic certificates and tokens only.

Usage: gateway.py DIR IDLE. DIR holds server.pem/server.key, expired.pem/expired.key,
named.pem/named.key and client.pem. Listens on three ports (a valid certificate for 127.0.0.1, an
expired one, and one naming only localhost), prints them on one line, then serves until no
connection has come for IDLE seconds, and removes the seed's scratch tree (DIR's parent).

Every reply first checks the frame as the real gateway would read it: one canonical JSON line
(`factory_common.encode`) from the pinned client certificate, with exactly the request fields
`gateway_github.allowed` accepts. A frame that differs gets `frame_mismatch`, which the controller
reports as an unavailable credential, so a client that frames the request differently shows up
as a different outcome.
"""
import json
import shutil
import socket
import ssl
import sys
import threading
import time
from pathlib import Path

DIR = Path(sys.argv[1])
IDLE = float(sys.argv[2])
CLOCK = 1767000000
FIELDS = {"op", "operation", "instance", "project", "github", "permissions"}
last = [time.monotonic()]


def encode(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate")
    return dict(pairs)


def reply(operation):
    """The scripted line for a binding's operation (bytes, without the newline unless given)."""
    ok = lambda result: encode(dict(ok=True, result=result)) + b"\n"
    token = "ghs_" + "x" * 36
    return {
        "expiring": encode(dict(ok=False, reason="gateway_github_policy_expiring")) + b"\n",
        "expiring-zero": encode(dict(ok=0, reason="gateway_github_policy_expiring")) + b"\n",
        "denied": encode(dict(ok=False, reason="gateway_denied")) + b"\n",
        "ok-one": encode(dict(ok=1, result=dict(token=token, expires=CLOCK + 10**6))) + b"\n",
        "soon": ok(dict(token=token, expires=CLOCK)),
        "late": ok(dict(token=token, expires=CLOCK + 10**6)),
        "float": ok(dict(token=token, expires=float(CLOCK + 10**6))),
        "bool": ok(dict(token=token, expires=True)),
        "spaced": ok(dict(token="has space", expires=CLOCK + 10**6)),
        "empty-token": ok(dict(token="", expires=CLOCK + 10**6)),
        "no-token": ok(dict(expires=CLOCK + 10**6)),
        "list-result": ok([1, 2]),
        "list": encode([1, 2]) + b"\n",
        "duplicate": b'{"ok":false,"ok":false}\n',
        "garbage": b"not json\n",
        "unterminated": encode(dict(ok=False, reason="gateway_github_policy_expiring")),
        "nothing": b"",
    }.get(operation, encode(dict(ok=False, reason="unknown_case")) + b"\n")


def serve(listener, ctx, pin):
    while True:
        conn, _ = listener.accept()
        last[0] = time.monotonic()
        try:
            conn.settimeout(10)
            with ctx.wrap_socket(conn, server_side=True) as channel:
                with channel.makefile("rb") as stream:
                    line = stream.readline(65537)
                peer = channel.getpeercert(True)
                try:
                    frame = json.loads(line, object_pairs_hook=unique)
                    request = frame["request"]
                    good = (line == encode(frame) + b"\n" and peer == pin
                            and set(frame) == {"subject", "request"} and frame["subject"] == "controller-1"
                            and set(request) == FIELDS and request["op"] == "github-token")
                except (ValueError, KeyError, TypeError):
                    good = False
                if good:
                    out = reply(request["operation"])
                else:
                    out = encode(dict(ok=False, reason="frame_mismatch")) + b"\n"
                channel.sendall(out)
        except (OSError, ssl.SSLError):
            pass
        finally:
            conn.close()
            last[0] = time.monotonic()


def listen(name, client):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.num_tickets = 0
    ctx.load_verify_locations(cadata=client)
    ctx.load_cert_chain(DIR / (name + ".pem"), DIR / (name + ".key"))
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    pin = ssl.PEM_cert_to_DER_cert(client)
    threading.Thread(target=serve, args=(listener, ctx, pin), daemon=True).start()
    return listener.getsockname()[1]


client = (DIR / "client.pem").read_text()
ports = [listen(name, client) for name in ("server", "expired", "named")]
print(" ".join(map(str, ports)), flush=True)
sys.stdout.close()
while time.monotonic() - last[0] < IDLE:
    time.sleep(1)
# The seed's scratch tree (certificates and operator directories) goes with the gateway.
if DIR.parent.name.startswith("mw-shadow-gateway-"):
    shutil.rmtree(DIR.parent, ignore_errors=True)
