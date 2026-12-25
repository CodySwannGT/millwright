"""Operator side of a workload socket or authenticated private listener. No controller or repository access."""

import base64
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
from contextlib import closing
import sqlite3
import ssl
import stat
import tempfile
import time
from urllib.parse import urlsplit

import bitwarden
import gateway_aws
import gateway_github
from core import Error, safe
from factory_common import Invalid, encode, private, require, run, sha, unique

PROVIDERS = {"bitwarden": bitwarden}
HEADERS = {"bearer": ("Authorization", "Bearer "), "token": ("Authorization", "Token "),
           "x-api-key": ("X-API-Key", "")}
SCOPE = {"purpose", "instance", "project", "operation", "environment", "subject", "binding"}


def protected(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and not info.st_mode & 0o077 and info.st_size <= 65536, "unsafe_gateway_file")
        value = stream.read(65537)
        require(0 < len(value) <= 65536, "invalid_gateway_file")
        return value


def public(home):
    key = home / "signer.pem"
    protected(key)
    raw = run(["openssl", "pkey", "-in", key, "-passin", "pass:", "-pubout", "-outform", "DER"],
              "invalid_signer", stdin=subprocess.DEVNULL)
    require(len(raw) == 44 and raw.startswith(bytes.fromhex("302a300506032b6570032100")), "invalid_signer")
    return base64.b64encode(raw).decode()


def init(home):
    home.mkdir(mode=0o700)
    run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", home / "signer.pem"], "signer_unavailable")
    return dict(public=public(home))


def endpoint(url, *, server=False):
    require(isinstance(url, str) and re.fullmatch(r"[!-~]{1,2048}", url)
            and not any(c in url for c in "\\#@"), "https_required")
    p = urlsplit(url)
    require(p.scheme == "https" and p.hostname and re.fullmatch(r"[a-z0-9.-]+", p.hostname)
            and p.port != 0 and not p.netloc.endswith(":"), "https_required")
    if server:
        require(not p.path and "?" not in url, "vault_origin_required")
    return p


def validate(policy):
    require(isinstance(policy, dict) and type(policy.get("schema")) is int and policy["schema"] in (1, 2),
            "invalid_policy")
    remote = policy["schema"] == 2
    required = {"schema", "provider", "remote" if remote else "socket", "expires", "operations"}
    optional = {"ticket", "github_provider"} if remote else {"ticket", "client_gid"}
    require(required <= set(policy) <= required | optional, "invalid_policy")
    require(type(policy["expires"]) is int and time.time() < policy["expires"] < 2**63, "expired")
    if "ticket" in policy:
        safe(policy["ticket"])
    provider = policy["provider"]
    public_only = provider == {"kind": "public"}
    ec2 = provider == {"kind": "ec2"}
    require(isinstance(provider, dict) and (public_only or ec2 or provider.get("kind") in PROVIDERS),
            "unsupported_provider")
    if "server" in provider:
        endpoint(provider["server"], server=True)
    ops = policy["operations"]
    require(isinstance(ops, list) and 1 <= len(ops) <= 64, "invalid_operations")
    # Only a dedicated AWS issuer may delegate role credentials. Never mix it with
    # arbitrary URLs, other APIs, CI, GitHub signing or local sockets.
    issuer = any(isinstance(op, dict) and op.get("auth") == "aws-role" for op in ops)
    require(not ec2 or issuer, "unsupported_provider")
    if issuer:
        require(remote and "github_provider" not in policy and not public_only
                and all(isinstance(op, dict) and op.get("auth") == "aws-role" for op in ops),
                "dedicated_aws_issuer_required")
    separate = "github_provider" in policy
    if separate:
        signer = policy["github_provider"]
        require(isinstance(signer, dict) and signer.get("kind") in PROVIDERS
                and signer.get("project") != provider.get("project")
                and any(isinstance(op, dict) and op.get("auth") == "github-app" for op in ops),
                "invalid_github_provider")
        if "server" in signer:
            endpoint(signer["server"], server=True)
    purpose = "millwright-aws-session-v1" if issuer else "millwright-capability-v1"
    subjects, names = set(), set()
    for op in ops:
        require(isinstance(op, dict) and op.get("auth") in (*HEADERS, "none", "verify", "github-app", "aws-role"),
                "invalid_operation")
        expected = {"scope", "auth", "fields"}
        if op["auth"] != "none" and not ec2:
            vault = signer if separate and op["auth"] == "github-app" else provider
            require(vault["kind"] in PROVIDERS, "provider_required")
            expected.add("secret")
            PROVIDERS[vault["kind"]].validate(vault, op["secret"])
        if issuer:
            require(op["fields"] == {}, "invalid_projection")
            expected.add("aws")
            gateway_aws.validate(op.get("aws"))
        elif op["auth"] == "github-app":
            require(remote and op["fields"] == {}, "private_github_controller_required")
            expected.add("github")
            gateway_github.validate(op.get("github"))
        elif op["auth"] != "verify":
            expected.add("url")
            endpoint(op["url"])
        else:
            require(op["fields"] == {}, "invalid_projection")
        require(set(op) == expected, "invalid_operation")
        s = op["scope"]
        require(isinstance(s, dict) and set(s) == SCOPE and s["purpose"] == purpose
                and all(re.fullmatch("[0-9a-f]{32}", s[k]) for k in ("instance", "binding")), "invalid_scope")
        subjects.add(tuple(safe(s[k]) for k in ("instance", "project", "subject", "environment")))
        names.add(safe(s["operation"]))
        fields = op["fields"]
        require(isinstance(fields, dict) and len(fields) <= 32, "invalid_projection")
        for name, path in fields.items():
            safe(name)
            require(isinstance(path, list) and 1 <= len(path) <= 12 and all(
                (type(part) is int and 0 <= part < 65536) or (isinstance(part, str) and 0 < len(part) <= 100)
                for part in path), "invalid_projection")
    require(len(names) == len(ops), "ambiguous_scope")
    require(public_only == all(op["auth"] == "none" or (separate and op["auth"] == "github-app") for op in ops), "unused_provider")
    if remote:
        clients = policy["remote"]["clients"]
        require(isinstance(clients, dict) and set(clients) == {s[2] for s in subjects}, "ambiguous_scope")
        if issuer:
            require(all(c["kind"] == "mtls" for c in clients.values())
                    and all(re.fullmatch(r"[a-z][a-z0-9._-]{0,90}", n) for n in names),
                    "private_aws_client_required")
            require(len({(op["scope"]["subject"], op["aws"]["profile"]) for op in ops}) == len(ops),
                    "duplicate_aws_profile")
        # A signing key must never double as a header credential. A controller
        # identity for issuance must never be shared with a workload or CI.
        others = [op for op in ops if op["auth"] != "github-app"]
        for op in ops:
            if op["auth"] == "github-app":
                subject = op["scope"]["subject"]
                require(clients[subject]["kind"] == "mtls" and all(
                    o["scope"]["subject"] != subject and o.get("secret") != op["secret"] for o in others),
                    "private_github_controller_required")
        return
    require(len(subjects) == 1, "ambiguous_scope")
    sock = Path(policy["socket"])
    require(sock.is_absolute() and 0 < len(bytes(sock)) < 104 and sock.name != ".."
            and sock.parent.resolve() == sock.parent, "invalid_socket")
    info = sock.parent.lstat()
    gid = policy.get("client_gid")
    require(info.st_uid == os.getuid() and stat.S_ISDIR(info.st_mode) and (
        (gid is None and stat.S_IMODE(info.st_mode) == 0o700)
        or (type(gid) is int and gid > 0 and info.st_gid == gid and stat.S_IMODE(info.st_mode) == 0o710)
    ), "unsafe_socket_directory")


def plan(home, candidate=None):
    private(home)
    policy = json.loads(protected(candidate or home / "policy.json"), object_pairs_hook=unique)
    validate(policy)
    value = dict(policy=policy, public=public(home), home=str(home))
    if policy["schema"] == 2:
        import gateway_remote
        _, value["server_sha256"] = gateway_remote.server(home, policy["remote"])
    return dict(**value, plan_sha256=sha(encode(value)))


def projection(content, fields, forbidden):
    if not fields:
        return {}
    body = json.loads(content, object_pairs_hook=unique)
    result = {}
    for name, path in fields.items():
        value = body
        for part in path:
            require((isinstance(value, dict) and isinstance(part, str))
                    or (isinstance(value, list) and type(part) is int), "invalid_projection")
            value = value[part]
        require(value is None or type(value) in (bool, int, float, str), "invalid_projection")
        require(not any(key in str(value) for key in forbidden), "unsafe_projection")
        result[name] = value
    require(len(encode(result)) <= 16384, "projection_too_large")
    return result


def fetch(op, secret, token):
    headers = {"Accept": "application/json", "User-Agent": "Millwright-Gateway"}
    if op["auth"] != "none":
        require(re.fullmatch(r"[!-~]{1,8192}", secret) and secret != token, "invalid_key")
        name, prefix = HEADERS[op["auth"]]
        headers[name] = prefix + secret
    p = endpoint(op["url"])
    # No system proxy, header forwarding, cookies, automatic redirects or arbitrary agent input.
    client = http.client.HTTPSConnection(p.hostname, p.port, timeout=10, context=ssl.create_default_context())
    try:
        signal.alarm(12)  # Absolute budget even for slowly streamed responses.
        client.request("GET", (p.path or "/") + ("?" + p.query if p.query else ""),
                       headers=headers)
        with client.getresponse() as response:
            if response.status in (401, 403):
                return "denied", {}
            if not 200 <= response.status < 300:
                return "unavailable", {}
            content = response.read(1048577) if op["fields"] else b""
            require(len(content) <= 1048576, "response_too_large")
            return "succeeded", projection(content, op["fields"], (secret, token) if token else ())
    finally:
        signal.alarm(0)
        client.close()


def sign(home, scope, sequence, expires, outcome):
    now = int(time.time())
    data = dict(scope, sequence=sequence, observed=now, expires=min(now + 120, expires), result=outcome)
    with tempfile.TemporaryDirectory(dir=home) as tmp:
        msg = Path(tmp) / "observation"
        msg.write_bytes(encode(data))
        sig = run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", home / "signer.pem",
                   "-in", msg], "signer_unavailable", timeout=5, stdin=subprocess.DEVNULL)
    return dict(data=data, signature=base64.b64encode(sig).decode())


def ledger(home):
    db = sqlite3.connect(home / "audit.sqlite")
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS calls (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER, subject TEXT, ticket TEXT,
        operation TEXT, plan TEXT, result TEXT, receipt BLOB)""")
    if "actor" not in {row["name"] for row in db.execute("PRAGMA table_info(calls)")}:
        db.execute("ALTER TABLE calls ADD COLUMN actor TEXT")
    return db


def inspect(home, operation):
    private(home)
    with closing(ledger(home)) as db:
        if operation is None:
            return [dict(row) for row in db.execute(
                "SELECT seq,at,subject,ticket,operation,plan,result,actor FROM calls ORDER BY seq DESC LIMIT 100")]
        row = db.execute("SELECT receipt, plan FROM calls WHERE operation=? ORDER BY seq DESC LIMIT 1",
                         (safe(operation),)).fetchone()
        require(row and row["receipt"] and row["plan"] == plan(home)["plan_sha256"], "no_current_receipt")
        item = json.loads(row["receipt"])
        require(item["data"]["expires"] > time.time(), "stale_receipt")
        return item


class Workload:
    def __init__(self, home, approved, db):
        self.home, self.approved, self.db = home, approved, db
        self.policy = approved["policy"]
        self.ops = {op["scope"]["operation"]: op for op in self.policy["operations"]}
        self.subject = None if "remote" in self.policy else self.policy["operations"][0]["scope"]["subject"]
        self.actor = None

    def current(self, token=None, slot="access-token"):
        private(self.home)
        require(time.time() < self.policy["expires"], "expired")
        raw = protected(self.home / "policy.json")
        require(encode(json.loads(raw, object_pairs_hook=unique)) == encode(self.policy), "policy_changed")
        require(self.approved["public"] == public(self.home), "signer_changed")
        if "remote" in self.policy:
            from gateway_remote import certificate
            require(sha(certificate(protected(self.home / "tls.pem").decode())) == self.approved["server_sha256"],
                    "server_changed")
        else:
            sock = Path(self.policy["socket"])
            info = sock.lstat()
            gid = self.policy.get("client_gid")
            require(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()
                    and (gid is None or info.st_gid == gid)
                    and stat.S_IMODE(info.st_mode) == (0o600 if gid is None else 0o660), "unsafe_socket")
        if token is not None:
            require(protected(self.home / slot).decode().strip() == token, "token_changed")

    def begin(self, operation, outcome):
        with self.db:
            return self.db.execute(
                "INSERT INTO calls(at,subject,ticket,operation,plan,result,actor) VALUES (?,?,?,?,?,?,?)",
                (int(time.time()), self.subject, self.policy.get("ticket"), operation,
                 self.approved["plan_sha256"], outcome, self.actor)).lastrowid

    def deny(self):
        self.begin(None, "rejected")
        return dict(ok=False, reason="gateway_denied")

    def handle(self, request):
        self.current()
        ops = {name: op for name, op in self.ops.items() if op["scope"]["subject"] == self.subject}
        if request == {"op": "list"}:
            return dict(ok=True, result=[dict(operation=k, fields=sorted(v["fields"])) for k, v in ops.items()
                                         if v["auth"] not in ("github-app", "aws-role")])
        if not (isinstance(request, dict) and isinstance(request.get("operation"), str)
                and request["operation"] in ops):
            return self.deny()
        operation = request["operation"]
        op = ops[operation]
        github = op["auth"] == "github-app"
        aws = op["auth"] == "aws-role"
        if aws:
            if not gateway_aws.allowed(request, op, self.actor):
                return self.deny()
        elif github:
            if not gateway_github.allowed(request, op, self.actor):
                return self.deny()
        elif request != dict(op="call", operation=operation):
            return self.deny()
        seq = self.begin(operation, "pending")
        separate = github and "github_provider" in self.policy
        provider = self.policy["github_provider" if separate else "provider"]
        slot = "github-access-token" if separate else "access-token"
        expiring = False
        try:
            token = secret = None
            if github:
                # Avoid an unnecessary vault read. Recheck at issuance after any provider delay.
                gateway_github.require_window(self.policy["expires"])
            if op["auth"] != "none" and provider["kind"] != "ec2":
                token = protected(self.home / slot).decode().strip()
                require(re.fullmatch(r"[!-~]+", token), "invalid_token")
                secret = PROVIDERS[provider["kind"]].resolve(provider, op["secret"], token)
                self.current(token, slot)
            if aws:
                result = gateway_aws.issue(op, provider, secret, self.actor, seq, self.policy["expires"])
                outcome = "succeeded"
            elif github:
                result = gateway_github.issue(op["github"], request["permissions"], secret, self.policy["expires"])
                require(result["token"] != token, "invalid_key")
                outcome = "succeeded"
            else:
                outcome, fields = ("succeeded", {}) if op["auth"] == "verify" else fetch(op, secret, token)
                result = dict(operation=operation, fields=fields)
            self.current(token, slot)
        except gateway_github.PolicyExpiring:
            expiring = True
            outcome = "unavailable"
        except (OSError, ValueError, TypeError, KeyError, IndexError, RecursionError,
                http.client.HTTPException, Error, Invalid):
            outcome = "unavailable"
        try:
            scope = op["scope"]
            if aws:
                # Session issuance cannot certify a downstream action or a readiness check.
                scope = dict(scope, grant=request["grant"], actor=self.actor)
            signature = sign(self.home, scope, seq, self.policy["expires"], outcome)
            self.current(token if outcome == "succeeded" else None, slot)
            receipt = encode(signature)
        except (OSError, ValueError, Invalid, Error, RecursionError):
            outcome, receipt = "unavailable", None
        with self.db:
            self.db.execute("UPDATE calls SET result=?, receipt=? WHERE seq=?", (outcome, receipt, seq))
        if expiring and receipt:
            # This detail is only for an authorized installation request. Keep receipt vocabulary stable.
            return dict(ok=False, reason="gateway_github_policy_expiring")
        if outcome != "succeeded":
            return dict(ok=False, reason="gateway_" + outcome)
        return dict(ok=True, result=result)


def deadline(*_):
    raise TimeoutError


def serve(home, approved):
    config = plan(home)
    require(approved == config["plan_sha256"], "plan_mismatch")
    policy = config["policy"]
    signal.signal(signal.SIGALRM, deadline)
    if "remote" in policy:
        import gateway_remote
        return gateway_remote.listen(home, config)
    path = Path(policy["socket"])
    with closing(ledger(home)) as db, socket.socket(socket.AF_UNIX) as listener:
        worker = Workload(home, config, db)
        with closing(os.fdopen(os.open(path.parent / ".gateway-lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
                                        0o600), "r+b")) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.path.lexists(path):
                st = path.lstat()
                require(stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid(), "socket_conflict")
                path.unlink()
            listener.bind(str(path))
            if "client_gid" in policy:
                os.chown(path, -1, policy["client_gid"])
                path.chmod(0o660)
            else:
                path.chmod(0o600)
            listener.listen(8)
            print(json.dumps(dict(ok=True, result="listening")), flush=True)
            while True:
                client, _ = listener.accept()
                with client:
                    try:
                        signal.alarm(3)
                        with client.makefile("rb") as stream:
                            line = stream.readline(1025)
                        signal.alarm(0)
                        require(len(line) <= 1024 and line.endswith(b"\n"), "invalid_frame")
                        request = json.loads(line, object_pairs_hook=unique)
                        reply = worker.handle(request)
                    except (ValueError, RecursionError, Invalid, OSError, Error):
                        reply = worker.deny()
                    finally:
                        signal.alarm(0)
                    try:
                        client.settimeout(3)
                        client.sendall(encode(reply) + b"\n")
                    except OSError:
                        pass
