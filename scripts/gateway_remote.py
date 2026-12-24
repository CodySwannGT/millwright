"""One authenticated, bounded JSON exchange per TLS connection. No administrative RPC."""

from contextlib import closing
import http.client
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import ssl
import subprocess
from urllib.parse import parse_qsl, urlencode, urlsplit

from core import Error, safe
from factory_common import Invalid, encode, private, read, require, run, sha, unique
import gateway_oidc

DENIED = "gateway_denied"
BAD = "invalid_remote"
NETWORKS = tuple(map(ipaddress.IPv4Network, ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def endpoint(config):
    address, port = config["address"], config["port"]
    require(isinstance(address, str) and type(port) is int and 1 <= port <= 65535, BAD)
    ip = ipaddress.IPv4Address(address)
    require(str(ip) == address and any(ip in net for net in NETWORKS), BAD)
    return address, port


def certificate(pem):
    require(isinstance(pem, str) and pem.count("-----BEGIN") == 1 and len(pem) < 8192, BAD)
    der = ssl.PEM_cert_to_DER_cert(pem)
    require(ssl.DER_cert_to_PEM_cert(der).strip() == pem.strip(), BAD)
    return der


def identity(home):
    home.mkdir(mode=0o700)
    # Distinct subjects let OpenSSL select the correct self-signed certificate
    # when multiple devices connect. Authorization still compares exact DER.
    subject = "/CN=millwright-client-" + secrets.token_hex(16)
    run(["openssl", "req", "-newkey", "rsa:3072", "-nodes", "-x509", "-sha256", "-days", "365",
         "-subj", subject, "-addext", "basicConstraints=critical,CA:FALSE",
         "-addext", "extendedKeyUsage=clientAuth", "-keyout", home / "client.key", "-out", home / "client.pem"],
        "client_identity_unavailable", stdin=subprocess.DEVNULL)
    return dict(kind="mtls", certificate=(home / "client.pem").read_text())


def identities(remote):
    require(isinstance(remote, dict) and set(remote) == {"address", "port", "clients"}, BAD)
    clients = remote["clients"]
    require(isinstance(clients, dict) and 1 <= len(clients) <= 64, BAD)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_OPTIONAL
    ctx.num_tickets = 0
    pins = set()
    for subject, client in clients.items():
        safe(subject)
        if client.get("kind") == "github":
            gateway_oidc.validate(client)
            pin = client["audience"]
        else:
            require(set(client) == {"kind", "certificate"} and client["kind"] == "mtls", BAD)
            pin = sha(certificate(client["certificate"]))
            ctx.load_verify_locations(cadata=client["certificate"])
        require(pin not in pins, "duplicate_remote_identity")
        pins.add(pin)
    return ctx


def server(home, remote):
    import gateway_host
    address, _ = endpoint(remote)
    ctx = identities(remote)
    cert, key = home / "tls.pem", home / "tls.key"
    gateway_host.protected(key)
    raw = certificate(gateway_host.protected(cert).decode())
    ctx.load_cert_chain(cert, key, password=b"")
    run(["openssl", "verify", "-CAfile", cert, "-verify_ip", address, "-purpose", "sslserver", cert], BAD)
    return ctx, sha(raw)


def authorize(remote, frame, peer, db):
    require(isinstance(frame, dict) and isinstance(frame.get("subject"), str), DENIED)
    subject = frame["subject"]
    client = remote["clients"].get(subject)
    require(client, DENIED)
    if client["kind"] == "github":
        require(not peer and set(frame) == {"subject", "token", "request"}, DENIED)
        actor = gateway_oidc.verify(frame["token"], client, db)
    else:
        require(peer and set(frame) == {"subject", "request"} and peer == certificate(client["certificate"]), DENIED)
        actor = "mtls:" + sha(peer)
    return subject, actor


def listen(home, config):
    import gateway_host as host
    remote = config["policy"]["remote"]
    ctx, digest = server(home, remote)
    require(digest == config["server_sha256"], "server_changed")
    with closing(host.ledger(home)) as db, socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(endpoint(remote))
        listener.listen(16)
        print(json.dumps(dict(ok=True, result="listening")), flush=True)
        while True:
            conn, _ = listener.accept()
            worker = host.Workload(home, config, db)
            try:
                signal.alarm(6)
                with conn, ctx.wrap_socket(conn, server_side=True) as channel:
                    try:
                        with channel.makefile("rb") as stream:
                            line = stream.readline(34817)
                        require(len(line) <= 34816 and line.endswith(b"\n"), DENIED)
                        frame = json.loads(line, object_pairs_hook=unique)
                        signal.alarm(16)
                        worker.subject, worker.actor = authorize(remote, frame, channel.getpeercert(True), db)
                        signal.alarm(0)
                        reply = worker.handle(frame["request"])
                    except (KeyError, TypeError, ValueError, RecursionError, Invalid, OSError, Error):
                        signal.alarm(0)
                        reply = worker.deny()
                    channel.settimeout(3)
                    channel.sendall(encode(reply) + b"\n")
            except OSError:
                pass
            finally:
                signal.alarm(0)


def job_token(audience):
    # Never send the runner's request credential to an operator-selected endpoint.
    url = urlsplit(os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"])
    require(url.scheme == "https" and url.port in (None, 443) and url.username is None and not url.fragment
            and re.fullmatch(r"[a-z0-9.-]+\.actions\.githubusercontent\.com", url.hostname or "")
            and url.path.startswith("/") and not url.path.startswith("//"), DENIED)
    query = parse_qsl(url.query, keep_blank_values=True, max_num_fields=64)
    require(not any(k.lower() == "audience" for k, v in query), DENIED)
    auth = os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]
    require(auth and isinstance(audience, str) and re.fullmatch(r"[!-~]{1,512}", audience), DENIED)
    with closing(http.client.HTTPSConnection(url.hostname, timeout=6)) as h:
        target = url.path + "?" + urlencode(query + [("audience", audience)])
        h.request("GET", target, headers={"Authorization": "Bearer " + auth, "Accept": "application/json"})
        with h.getresponse() as response:
            require(response.status == 200, DENIED)
            token = json.loads(response.read(65537), object_pairs_hook=unique)["value"]
            require(isinstance(token, str) and 0 < len(token) <= 32768, DENIED)
            return token


def exchange(path, request, *, config=None):
    import gateway_host
    try:
        if config is None:
            config = read(path)
        base = {"address", "port", "certificate", "subject", "kind"}
        job = config["kind"] == "github"
        require(job or config["kind"] == "mtls", BAD)
        require(set(config) == (base | {"audience"} if job else base), BAD)
        target = endpoint(config)
        frame = dict(subject=safe(config["subject"]), request=request)
        pin = certificate(config["certificate"])
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_verify_locations(cadata=config["certificate"])
        if job:
            frame["token"] = job_token(config["audience"])
        else:
            require(path.is_absolute() and path.resolve() == path, BAD)
            private(path.parent)
            key = path.parent / "client.key"
            gateway_host.protected(key)
            ctx.load_cert_chain(path.parent / "client.pem", key, password=b"")
        with socket.create_connection(target, timeout=6) as conn, ctx.wrap_socket(conn, server_hostname=target[0]) as s:
            require(s.getpeercert(True) == pin, DENIED)
            s.settimeout(70)
            s.sendall(encode(frame) + b"\n")
            with s.makefile("rb") as stream:
                line = stream.readline(65537)
            require(line.endswith(b"\n"), BAD)
            return json.loads(line, object_pairs_hook=unique)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, http.client.HTTPException, Error, Invalid):
        raise Invalid("gateway_unavailable") from None
