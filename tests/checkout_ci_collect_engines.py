"""`millwright ci collect` in Rust against scripts/ci_collect.py, the script it ports (#234).

Each case runs the same command line twice on twin copies of one operator home (and, to record,
one controller home): once as the script and once in Rust. A stand-in GitHub API serves both over
TLS, with certificates from a throwaway CA that `SSL_CERT_FILE` names, and logs every request. The
output, exit status, requests (byte for byte), cursor, quota, outbox pages and recorded
measurements must be identical.

Both sides reach the stand-in in place of api.github.com, still checking api.github.com's
certificate: the script through a patched `socket.create_connection`, the binary through
`MW_DEBUG_CONNECT`. Both read one pinned clock: `time.time` in the script, `MW_DEBUG_CLOCK` in the
binary. Only debug builds read those two variables, so the Rust side is a debug binary: MW_DEBUG_BIN,
else `cargo build --locked` in this checkout or in `$GITHUB_WORKSPACE` (a no-op when it is current),
else the test fails and says how to build one. It never skips.

It needs a source checkout, so it is not named test_*: the installed acceptance suite, which
discovers test_*.py in a package that has no target/debug, never collects it. CI names it in the
smoke list, where `$GITHUB_WORKSPACE` holds the debug build `cargo test` made. Run it with
`python3 -m unittest checkout_ci_collect_engines` from tests/.

The port reproduces CPython 3.14, so the script runs on it: MW_PYTHON314 names it, or python3
already is 3.14.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qsl

from helper import BIN, ROOT, reproduced_python
from test_control import git, repo

HEAD = "a" * 40
REPO = {"id": 37, "full_name": "Sample/Garden", "disabled": False, "archived": False}
GOOD = "--project garden --repository-id 37".split()


def debug_bin():
    """The debug `millwright` to test, built from the checkout when there is one."""
    named = os.environ.get("MW_DEBUG_BIN")
    if named:
        if not Path(named).is_file():
            raise AssertionError(f"MW_DEBUG_BIN={named} is not a file: build it with `cargo build --locked`")
        return Path(named)
    workspace = os.environ.get("GITHUB_WORKSPACE")
    for checkout in (ROOT, Path(workspace) if workspace else None):
        if checkout and (checkout / "Cargo.toml").is_file() and (checkout / "src/main.rs").is_file():
            p = subprocess.run(["cargo", "build", "--locked", "--bin", "millwright"], cwd=checkout,
                               capture_output=True, text=True)
            if p.returncode:
                raise AssertionError(f"`cargo build --locked` failed in {checkout}:\n{p.stderr[-3000:]}")
            return checkout / "target/debug/millwright"
    raise AssertionError(
        "needs a debug build of millwright (only debug builds read MW_DEBUG_CLOCK and MW_DEBUG_CONNECT) "
        "and found no checkout to build one: run `cargo build --locked` in a Millwright checkout and set "
        "MW_DEBUG_BIN=<checkout>/target/debug/millwright")


def iso(n):
    return datetime.fromtimestamp(n, timezone.utc).isoformat().replace("+00:00", "Z")


def run(rid, at, attempt=1, status="completed", **changes):
    return dict(dict(id=rid, run_attempt=attempt, created_at=iso(at), status=status, workflow_id=4,
                     head_sha=HEAD, repository=REPO, name="private run"), **changes)


def job(jid, rid, at, attempt=1, result="success", **changes):
    return dict(dict(id=jid, status="completed", run_id=rid, run_attempt=attempt, head_sha=HEAD,
                     labels=["private"], name="private job", steps=["private"], created_at=iso(at),
                     started_at=iso(at + 3), completed_at=iso(at + 13), conclusion=result), **changes)


def reply(body, status="200 OK", headers=(), length=True):
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    lines = [f"HTTP/1.1 {status}", "Content-Type: application/json", *headers]
    if length:
        lines.append(f"Content-Length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def chunked(body, sizes=(7, 100, 3)):
    out, i, n = b"", 0, 0
    while i < len(body):
        size = sizes[n % len(sizes)]
        out += b"%x\r\n" % len(body[i:i + size]) + body[i:i + size] + b"\r\n"
        i, n = i + size, n + 1
    return out + b"0\r\n\r\n"


class StandIn:
    """A TLS server that answers each request from `handler(head)` and logs the request head."""

    def __init__(self, cert, key):
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cert, key)
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.log = []
        self.handler = lambda head: reply({"message": "Not Found"}, "404 Not Found")
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                raw, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(raw,), daemon=True).start()

    def serve(self, raw):
        try:
            raw.settimeout(30)
            with self.ctx.wrap_socket(raw, server_side=True) as c:
                head = b""
                while b"\r\n\r\n" not in head:
                    chunk = c.recv(65536)
                    if not chunk:
                        return
                    head += chunk
                self.log.append(head)
                c.sendall(self.handler(head))
        except (OSError, ssl.SSLError):
            pass
        finally:
            raw.close()


# The script as the binary would run it, with the clock and api.github.com's address pinned.
REFERENCE = r"""
import os, socket, sys, time
clock = float(os.environ["PIN_CLOCK"])
time.time = lambda: clock
host, port = os.environ["PIN_CONNECT"].rsplit(":", 1)
real = socket.create_connection
def create_connection(address, *a, **k):
    if tuple(address) == ("api.github.com", 443):
        address = (host, int(port))
    return real(address, *a, **k)
socket.create_connection = create_connection
ref = os.environ["PIN_SCRIPT"]
sys.argv = [ref, *sys.argv[1:]]
exec(compile(open(ref, "rb").read(), ref, "exec"), {"__name__": "__main__", "__file__": ref})
"""


class Collect(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.python = reproduced_python()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name).resolve()
        # One installation for both sides: the debug binary as bin/millwright beside the scripts,
        # so both `rpc` to the same controller.
        inst = cls.root / "inst"
        (inst / "bin").mkdir(parents=True)
        for part in ("scripts", "engine", "docs", "skills", "examples"):
            shutil.copytree(ROOT / part, inst / part, ignore=shutil.ignore_patterns("__pycache__"))
        for part in ("LICENSE", "AGENTS.md"):
            shutil.copy2(ROOT / part, inst / part)
        shutil.copy2(debug_bin(), inst / "bin/millwright")
        cls.inst = inst
        ca = cls.root / "ca"
        ca.mkdir()
        cls.ca = ca

        def openssl(*args):
            subprocess.run(["openssl", *args], cwd=ca, check=True, capture_output=True)

        openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                "-keyout", "ca.key", "-out", "ca.pem", "-subj", "/CN=Stand-in CA", "-days", "2",
                "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        (ca / "index.txt").write_text("")
        (ca / "serial").write_text("01\n")
        (ca / "ca.cnf").write_text("\n".join([
            "[ ca ]", "default_ca = d", "[ d ]", "database = index.txt", "new_certs_dir = .",
            "serial = serial", "default_md = sha256", "policy = p", "unique_subject = no",
            "copy_extensions = none", "[ p ]", "commonName = supplied", "[ ext ]",
            "basicConstraints = critical,CA:FALSE", "keyUsage = critical,digitalSignature",
            "extendedKeyUsage = serverAuth", "subjectAltName = $ENV::SAN",
            # Python's default context verifies strictly (VERIFY_X509_STRICT): it wants both.
            "subjectKeyIdentifier = hash", "authorityKeyIdentifier = keyid"]) + "\n")
        now = time.time()

        def stamp(t):
            return time.strftime("%Y%m%d%H%M%SZ", time.gmtime(t))

        def leaf(name, san, start, end, signer=("ca.pem", "ca.key")):
            openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-keyout", f"{name}.key", "-out", f"{name}.csr", "-subj", "/CN=api.github.com")
            subprocess.run(["openssl", "ca", "-batch", "-config", "ca.cnf", "-cert", signer[0], "-keyfile",
                            signer[1], "-in", f"{name}.csr", "-out", f"{name}.pem", "-startdate",
                            stamp(start), "-enddate", stamp(end), "-extensions", "ext", "-notext"],
                           cwd=ca, check=True, capture_output=True, env=dict(os.environ, SAN=san))
            return ca / f"{name}.pem", ca / f"{name}.key"

        cls.servers = {
            "good": StandIn(*leaf("good", "DNS:api.github.com", now - 3600, now + 86400)),
            "wrong_host": StandIn(*leaf("wrong", "DNS:api.example.com", now - 3600, now + 86400)),
            "expired": StandIn(*leaf("expired", "DNS:api.github.com", now - 7200, now - 3600)),
        }
        openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                "-keyout", "other.key", "-out", "other.pem", "-subj", "/CN=Other CA", "-days", "2",
                "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        cls.servers["untrusted"] = StandIn(*leaf("untrusted", "DNS:api.github.com", now - 3600, now + 86400,
                                                 ("other.pem", "other.key")))

    @classmethod
    def tearDownClass(cls):
        for s in cls.servers.values():
            s.sock.close()
        cls.tmp.cleanup()

    def setUp(self):
        if self.python is None:
            self.fail("needs Python 3.14, the version the port reproduces: set MW_PYTHON314")
        self.work = Path(tempfile.mkdtemp(dir=self.root))
        bin_dir = self.work / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text("#!/bin/sh\nexec python3 -c 'import os, sys; sys.stdout.buffer.write("
                                    "bytes.fromhex(os.environ.get(\"FAKE_TOKEN\", b\"gho_stand-in\\n\".hex())))'\n")
        (bin_dir / "gh").chmod(0o755)
        self.path = f"{bin_dir}:{self.python}:{os.environ['PATH']}"
        self.state = self.work / "state"
        self.state.mkdir()
        (self.state / "operator").mkdir(mode=0o700)
        self.clock = (int(time.time()) // 60) * 60
        self.world = dict(repo=REPO, runs=[], jobs={}, raw={})
        self.server = "good"
        self.n = 0

    def github(self, head):
        w = self.world
        target = head.split(b" ")[1].decode()
        if target in w["raw"]:
            raw = w["raw"][target]
            return raw(head) if callable(raw) else raw
        path, _, query = target.partition("?")
        q = dict(parse_qsl(query))
        if path == "/repos/Sample/Garden":
            return reply(w["repo"])
        if path == "/repos/Sample/Garden/actions/runs":
            etag = w.get("etag")
            if etag and b"\r\nIf-None-Match: " + etag.encode() + b"\r\n" in head:
                return b"HTTP/1.1 304 Not Modified\r\nETag: " + etag.encode() + b"\r\n\r\n"
            page = int(q["page"])
            body = dict(total_count=len(w["runs"]) + w.get("more_runs", 0),
                        workflow_runs=w["runs"][(page - 1) * 100:page * 100])
            return reply(body, headers=[f"ETag: {etag}"] if etag else [])
        m = re.fullmatch(r"/repos/Sample/Garden/actions/runs/(\d+)/attempts/(\d+)/jobs", path)
        if m:
            rows = w["jobs"].get(f"{m[1]}/{m[2]}", [])
            page = int(q["page"])
            body = dict(total_count=len(rows) + w.get("more_jobs", 0), jobs=rows[(page - 1) * 100:page * 100])
            return reply(body)
        return reply({"message": "Not Found"}, "404 Not Found")

    def engine(self, engine, argv, stdin=b"", env=None):
        self.n += 1
        side = self.work / f"{self.n}-{engine}"
        shutil.copytree(self.state, side, symlinks=True)
        server = self.servers[self.server]
        server.handler = self.github
        server.log = []
        e = dict(PATH=self.path, HOME=str(side), MW_HOME=str(side / "home"),
                 MW_OPERATOR_HOME=str(side / "operator"), SSL_CERT_FILE=str(self.ca / "ca.pem"))
        e.update(env or {})
        e = {k: str(v).replace("SIDE", str(side)) for k, v in e.items()}
        argv = [a.replace("SIDE", str(side)) for a in argv]
        if engine == "python":
            e.update(PIN_CLOCK=str(self.clock), PIN_CONNECT=f"127.0.0.1:{server.port}",
                     PIN_SCRIPT=str(self.inst / "scripts/ci_collect.py"))
            cmd = ["python3", "-I", "-B", "-c", REFERENCE, *argv]
        else:
            e.update(MW_DEBUG_CLOCK=str(self.clock), MW_DEBUG_CONNECT=f"api.github.com=127.0.0.1:{server.port}")
            cmd = [self.inst / "bin/millwright", "ci", "collect", *argv]
        p = subprocess.run(cmd, input=stdin, capture_output=True, env=e, timeout=300)
        files = {}
        for base in ("operator", "outbox"):
            for f in sorted((side / base).rglob("*")) if (side / base).exists() else []:
                if f.is_file() and not f.name.startswith("tmp"):
                    files[str(f.relative_to(side))] = (f.read_bytes(), f.stat().st_mode & 0o777)
        return side, p, list(server.log), files

    def measurements(self, side):
        if not (side / "home").exists():
            return None
        out = {}
        for metric in ("ci.job", "ci.job_seconds", "ci.queue_seconds", "ci.retry"):
            p = subprocess.run([self.inst / "bin/millwright", "rpc"], input=json.dumps(dict(
                schema=1, op="metrics.query", args=dict(project="garden", metric=metric))),
                capture_output=True, text=True, env=dict(PATH=self.path, HOME=str(side), MW_HOME=str(side / "home")))
            out[metric] = json.loads(p.stdout).get("result", {}).get("stats")
        return out

    def same(self, argv, stdin=b"", env=None):
        py_side, py, py_log, py_files = self.engine("python", argv, stdin, env)
        rs_side, rs, rs_log, rs_files = self.engine("rust", argv, stdin, env)
        label = " ".join(argv)
        self.assertEqual(rs.stdout.decode(), py.stdout.decode(), label)
        self.assertEqual(rs.returncode, py.returncode, label)
        if py.stderr.startswith(b"Traceback"):
            self.assertTrue(rs.stderr.startswith(b"Traceback"), label)
        else:
            self.assertEqual(rs.stderr, py.stderr, label)
        self.assertEqual(rs_log, py_log, label)
        self.assertEqual(rs_files.keys(), py_files.keys(), label)
        for name in py_files:
            self.assertEqual(rs_files[name], py_files[name], (label, name))
        self.assertEqual(self.measurements(rs_side), self.measurements(py_side), label)
        shutil.rmtree(self.state)
        shutil.move(py_side, self.state)
        shutil.rmtree(rs_side)
        return json.loads(py.stdout) if py.stdout.startswith(b"{") else py.stdout.decode()

    def reset(self):
        """Forget the cursor and quota, so the next case starts without backoff."""
        shutil.rmtree(self.state / "operator/.ci-collect", ignore_errors=True)

    def sample(self, runs=3, jobs=2):
        at = self.clock - 600
        self.world["runs"] = [run(100 + i, at + i) for i in range(runs)]
        self.world["jobs"] = {f"{100 + i}/1": [job(1000 + 10 * i + k, 100 + i, at + i, result=r)
                                               for k, r in zip(range(jobs), ("success", "failure", "skipped"))]
                              for i in range(runs)}

    def signer(self, name="signer.pem", algorithm="ed25519"):
        keys = self.state / "keys"
        keys.mkdir(mode=0o700, exist_ok=True)
        key = keys / name
        subprocess.run(["openssl", "genpkey", "-algorithm", algorithm, "-out", key], check=True, capture_output=True)
        key.chmod(0o600)
        (self.state / "outbox").mkdir(mode=0o700, exist_ok=True)
        return ["--outbox", "SIDE/outbox", "--sign-key", f"SIDE/keys/{name}", "--producer", "garden-ci"]

    def test_arguments_help_and_refusals(self):
        self.sample()
        for argv in ([], ["-h"], ["--help"], ["Sample/Garden"], ["Sample/Garden", "--project", "garden"],
                     ["Sample/Garden", *GOOD, "--days", "x"], ["Sample/Garden", *GOOD, "--repository-id", "٣٧"],
                     ["Sample/Garden", *GOOD, "--record", "--outbox", "/x"],
                     ["Sample/Garden", *GOOD, "--outbox", "/x", "--record", "-h"],
                     ["Sample/Garden", *GOOD, "-h", "--outbox", "/x", "--record"],
                     ["Sample/Garden", *GOOD, "--rec"], ["Sample/Garden", *GOOD, "extra"],
                     ["Sample/Garden", "--project", "gar..den", "--repository-id", "37"],
                     ["Sample/Garden.git", *GOOD], ["Sample/Garden.", *GOOD], ["Sample/Gar..den", *GOOD],
                     ["-Sample/Garden", *GOOD], ["Sample/Garden", "--project", "garden", "--repository-id", "0"],
                     ["Sample/Garden", "--project", "garden", "--repository-id", str(2**63)],
                     ["Sample/Garden", *GOOD, "--days", "0"], ["Sample/Garden", *GOOD, "--days", "30"],
                     ["Sample/Garden", *GOOD, "--requests", "0"], ["Sample/Garden", *GOOD, "--requests", "151"],
                     ["Sample/Garden", *GOOD, "--producer", "garden-ci"],
                     ["Sample/Garden", *GOOD, "--sign-key", "/x"],
                     ["Sample/Garden", *GOOD, "--outbox", "outbox", "--sign-key", "/x", "--producer", "p"],
                     ["Sample/Garden", *GOOD, "--outbox", "/x"],
                     ["Sample/Garden", *GOOD, "--outbox", "/x", "--sign-key", "/x", "--producer", "a..b"],
                     ["Sample/Garden", *GOOD, "--outbox", "SIDE/../x", "--sign-key", "/x", "--producer", "p"]):
            with self.subTest(argv=argv):
                self.same(argv)
        for columns in (30, 80, 120):
            self.same(["--help"], env=dict(COLUMNS=columns))

    def test_outbox_keys_and_folders(self):
        self.sample()
        args = self.signer()
        self.signer("rsa.pem", "rsa")
        (self.state / "keys/garbage.pem").write_text("not a key\n")
        (self.state / "keys/garbage.pem").chmod(0o600)
        (self.state / "keys/open.pem").write_bytes((self.state / "keys/signer.pem").read_bytes())
        (self.state / "keys/open.pem").chmod(0o644)
        (self.state / "loose").mkdir(mode=0o755)
        (self.state / "loose/signer.pem").write_bytes((self.state / "keys/signer.pem").read_bytes())
        (self.state / "loose/signer.pem").chmod(0o600)
        (self.state / "shared").mkdir(mode=0o755)
        (self.state / "linked").symlink_to(self.state / "outbox")
        key = args.index("--sign-key") + 1
        for change in (("--sign-key", "SIDE/keys/missing.pem"), ("--sign-key", "SIDE/keys/open.pem"),
                       ("--sign-key", "SIDE/keys/garbage.pem"), ("--sign-key", "SIDE/keys/rsa.pem"),
                       ("--sign-key", "SIDE/loose/signer.pem"), ("--sign-key", "SIDE/keys/./signer.pem"),
                       ("--sign-key", "keys/signer.pem"), ("--outbox", "SIDE/shared"),
                       ("--outbox", "SIDE/linked"), ("--outbox", "SIDE/missing"), ("--outbox", "SIDE//outbox/")):
            argv = list(args)
            argv[argv.index(change[0]) + 1] = change[1]
            with self.subTest(change=change):
                self.same(["Sample/Garden", *GOOD, *argv])
                self.reset()
        self.assertEqual(args[key], "SIDE/keys/signer.pem")

    def test_preview_quota_and_backoff(self):
        self.sample(runs=3, jobs=2)
        self.world["runs"].append(run(110, self.clock - 500, attempt=2, status="in_progress"))
        self.world["jobs"]["110/1"] = [job(1100, 110, self.clock - 500, attempt=1)]
        self.world["runs"].append(run(111, self.clock - 400))
        self.world["jobs"]["111/1"] = []
        out = self.same(["Sample/Garden", *GOOD])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["result"]["attempts"], 5)
        self.assertFalse(out["result"]["complete"])
        self.same(["Sample/Garden", *GOOD, "--requests", "2"])
        self.same(["Sample/Garden", *GOOD, "--producer", ""])
        # The day's budget, then a backoff from an earlier failure.
        quota = self.state / "operator/.ci-collect/37/quota.json"
        quota.write_text(json.dumps(dict(day=self.clock // 86400, used=150, retry=0)))
        self.same(["Sample/Garden", *GOOD])
        quota.write_text(json.dumps(dict(day=self.clock // 86400, used=1, retry=self.clock + 5)))
        self.same(["Sample/Garden", *GOOD])
        quota.write_text(json.dumps(dict(day=self.clock // 86400 - 1, used=150, retry=self.clock - 5)))
        self.same(["Sample/Garden", *GOOD, "--requests", "1"])
        # More than 100 runs, then a window too dense to list: split it until the budget ends.
        self.reset()
        self.world["runs"] = [run(200 + i, self.clock - 900 + i) for i in range(101)]
        self.same(["Sample/Garden", *GOOD, "--requests", "4"])
        self.reset()
        self.world["more_runs"] = 2000
        self.same(["Sample/Garden", *GOOD, "--requests", "9"])

    def test_pages_github_may_send(self):
        self.sample(runs=1, jobs=2)
        runs = "/repos/Sample/Garden/actions/runs"
        jobs = "/repos/Sample/Garden/actions/runs/100/attempts/1/jobs?per_page=100&page=1"
        base = self.github
        body = json.dumps(dict(total_count=2, jobs=self.world["jobs"]["100/1"])).encode()
        cases = {
            "rate limited": reply({}, "403 Forbidden", ["Retry-After: 120"]),
            "rate reset": reply({}, "429 Too Many Requests", [f"X-RateLimit-Reset: {self.clock + 900}",
                                                               "Retry-After: x"]),
            "superscript": reply({}, "403 Forbidden", ["Retry-After: 1\xb2"]),
            "huge wait": reply({}, "403 Forbidden", ["Retry-After: 9", "Retry-After: 9"]),
            "server error": reply({}, "502 Bad Gateway"),
            "not modified": b"HTTP/1.1 304 Not Modified\r\n\r\n",
            "chunked": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: Chunked\r\n\r\n" + chunked(body),
            "broken chunk": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n" + body,
            "bad last chunk": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n" % len(body) + body
                              + b"\r\nzz\r\n\r\n",
            "chunk extension": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n%x;a=b\r\n" % len(body) + body
                               + b"\r\n0x0 \r\nX-Trailer: 1\r\n\r\n",
            "short chunk": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n" % (len(body) + 9) + body,
            "until close": b"HTTP/1.1 200 OK\r\n\r\n" + body,
            "short length": b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % (len(body) + 50) + body,
            "long length": b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n" + body,
            "bad length": b"HTTP/1.1 200 OK\r\nContent-Length: -5\r\n\r\n" + body,
            "continue": b"HTTP/1.1 100 Continue\r\nX-A: 1\r\n\r\n" + reply(body),
            "folded": b"HTTP/1.1 200 OK\r\nX-Folded: a\r\n b\r\nContent-Length: %d\r\n\r\n" % len(body) + body,
            "http 2": b"HTTP/2.0 200 OK\r\n\r\n" + body,
            "no status": b"garbage\r\n\r\n",
            "many headers": b"HTTP/1.1 200 OK\r\n" + b"X-A: 1\r\n" * 100 + b"\r\n" + body,
            "99 headers": b"HTTP/1.1 200 OK\r\n" + b"X-A: 1\r\n" * 98 + b"Content-Length: %d\r\n\r\n" % len(body)
                          + body,
            "oversize": reply(b" " * (8 << 20) + body),
            "bad json": reply(b"{"),
            "duplicate": reply(body[:-1] + b', "jobs": []}'),
            "null": reply(b"null"),
            "list": reply(b"[]"),
            "utf-16": reply(body.decode().encode("utf-16")),
            "closed": b"",
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                self.reset()
                self.world["raw"] = {jobs: raw}
                self.same(["Sample/Garden", *GOOD])
        # Rows GitHub would not send: each refusal and its reason match.
        rows = {
            "runs not a list": dict(total_count=1, workflow_runs={"a": 1}),
            "empty string runs": dict(total_count=0, workflow_runs=""),
            "count changed": dict(total_count=2, workflow_runs=self.world["runs"]),
            "count as float": dict(total_count=1.0, workflow_runs=self.world["runs"]),
            "count as bool": dict(total_count=True, workflow_runs=self.world["runs"]),
            "other repository": dict(total_count=1, workflow_runs=[dict(self.world["runs"][0],
                                                                       repository=dict(REPO, id=38))]),
            "renamed": dict(total_count=1, workflow_runs=[dict(self.world["runs"][0],
                                                              repository=dict(REPO, full_name="sample/GARDEN"))]),
            "archived": dict(total_count=1, workflow_runs=[dict(self.world["runs"][0],
                                                               repository=dict(REPO, archived=1))]),
            "float id": dict(total_count=1, workflow_runs=[dict(self.world["runs"][0],
                                                               repository=dict(REPO, id=37.0))]),
            "no name": dict(total_count=1, workflow_runs=[dict(self.world["runs"][0],
                                                              repository=dict(id=37, full_name=None))]),
            "bad status": dict(total_count=1, workflow_runs=[dict(self.world["runs"][0], status="done")]),
            "list status": dict(total_count=1, workflow_runs=[dict(self.world["runs"][0], status=[])]),
            "future": dict(total_count=1, workflow_runs=[dict(self.world["runs"][0],
                                                             created_at=iso(self.clock + 86400 * 3))]),
            "bad head": dict(total_count=1, workflow_runs=[dict(self.world["runs"][0], head_sha="A" * 40)]),
            "bad workflow": dict(total_count=1, workflow_runs=[dict(self.world["runs"][0], workflow_id=0)]),
            "string attempt": dict(total_count=1, workflow_runs=[dict(self.world["runs"][0], run_attempt="1")]),
            "twice": dict(total_count=2, workflow_runs=self.world["runs"] * 2),
        }
        for name, page in rows.items():
            with self.subTest(name=name):
                self.reset()
                self.world["raw"] = {}
                self.github = lambda head, page=page: (reply(page) if head.startswith(b"GET " + runs.encode())
                                                        else base(head))
                self.same(["Sample/Garden", *GOOD])
        self.github = base
        job_rows = {
            "other run": [job(1, 99, self.clock - 600)], "string jobs": "ab", "dict jobs": {"a": 1, "b": 2},
            "queued job": [job(1, 100, self.clock - 600, status="queued"), job(2, 100, self.clock - 600)],
            "int labels": [job(1, 100, self.clock - 600, labels=[1]), job(2, 100, self.clock - 600)],
        }
        for name, rows in job_rows.items():
            with self.subTest(name=name):
                self.reset()
                self.world["raw"] = {jobs: reply(dict(total_count=2, jobs=rows))}
                self.same(["Sample/Garden", *GOOD])
        for name, repo_page in {"moved": dict(REPO, id=38), "disabled": dict(REPO, disabled=True),
                                "list": [], "missing": {}}.items():
            with self.subTest(name=name):
                self.reset()
                self.world["raw"] = {"/repos/Sample/Garden": reply(repo_page)}
                self.same(["Sample/Garden", *GOOD])

    def test_refused_where_serde_cannot_hold_the_page(self):
        """A documented difference: Rust refuses a page with an integer beyond 64 bits, NaN, a lone
        surrogate or nesting deeper than 512, which Python reads, with the reason and backoff of any
        unreadable page. GitHub sends none of them."""
        self.sample(runs=1, jobs=1)
        jobs = "/repos/Sample/Garden/actions/runs/100/attempts/1/jobs?per_page=100&page=1"
        page = json.dumps(dict(total_count=1, jobs=self.world["jobs"]["100/1"])).encode()
        for extra in (b"10" * 20, b"NaN", b'"\\ud800"', b"[" * 600 + b"]" * 600):
            with self.subTest(extra=extra):
                self.world["raw"] = {jobs: reply(page[:-1] + b', "extra": ' + extra + b"}")}
                _, py, _, _ = self.engine("python", ["Sample/Garden", *GOOD])
                _, rs, _, files = self.engine("rust", ["Sample/Garden", *GOOD])
                self.assertTrue(json.loads(py.stdout)["ok"], py.stdout)
                self.assertEqual(json.loads(rs.stdout),
                                 dict(schema=1, ok=False, reason="invalid_ci_metadata_or_transport"))
                quota = json.loads(files["operator/.ci-collect/37/quota.json"][0])
                self.assertEqual(quota["retry"], self.clock + 60)

    def test_certificates_and_tokens(self):
        self.sample(runs=1, jobs=1)
        for server in ("wrong_host", "expired", "untrusted"):
            with self.subTest(server=server):
                self.reset()
                self.server = server
                self.same(["Sample/Garden", *GOOD])
        self.server = "good"
        for token in (b"", b"two words\n", b"\xff\n", b"  \x1c gho_x \xc2\xa0\n", b"x" * 8193):
            with self.subTest(token=token[:20]):
                self.reset()
                self.same(["Sample/Garden", *GOOD], env=dict(FAKE_TOKEN=token.hex()))
        self.reset()
        self.same(["Sample/Garden", *GOOD], env=dict(PATH="/nonexistent:" + self.python))
        grant = dict(repository_id=37, repository="Sample/Garden", permissions={"actions": "read"},
                     expires=self.clock + 3600, token="ghs_grant")
        for name, change in {"valid": {}, "float id": dict(repository_id=37.0), "big id": dict(repository_id=2**70),
                             "true id": dict(repository_id=True), "other repo": dict(repository="sample/garden"),
                             "more permissions": dict(permissions={"actions": "read", "contents": "read"}),
                             "expired": dict(expires=self.clock + 4), "too long": dict(expires=self.clock + 3661),
                             "string expiry": dict(expires="soon"), "no expiry": dict(expires=None),
                             "list token": dict(token=["x"]), "spaced token": dict(token="a b"),
                             "surrogate token": dict(token="\ud800")}.items():
            with self.subTest(grant=name):
                self.reset()
                body = json.dumps(dict(grant, **change)).encode()
                self.same(["Sample/Garden", *GOOD, "--app-stdin"], stdin=body)
        for name, body in {"missing token": json.dumps({k: v for k, v in grant.items() if k != "token"}),
                           "duplicate": json.dumps(grant)[:-1] + ', "token": "x"}', "list": "[]",
                           "nan expiry": json.dumps(grant).replace(str(self.clock + 3600), "NaN"),
                           "infinite": json.dumps(grant).replace(str(self.clock + 3600), "Infinity"),
                           "truncated": json.dumps(dict(grant, pad="x" * 17000)), "empty": ""}.items():
            with self.subTest(grant=name):
                self.reset()
                self.same(["Sample/Garden", *GOOD, "--app-stdin"], stdin=body.encode())

    def test_outbox_resume_replay_and_rescan(self):
        self.sample(runs=3, jobs=2)
        self.world["etag"] = '"runs-1"'
        args = ["Sample/Garden", *GOOD, *self.signer()]
        first = self.same([*args, "--requests", "3"])
        self.assertTrue(first["result"]["pending"], first)
        folder = self.state / "operator/.ci-collect/37"

        def cursor():
            path, = [p for p in folder.glob("*.json") if p.name != "quota.json"]
            return path

        earlier = cursor().read_bytes()
        done = self.same(args)
        self.assertTrue(done["result"]["complete"], done)
        # A new scan keeps the runs page's ETag; unchanged runs then answer 304.
        self.same(args)
        self.same(args)
        # A cursor from before the last delivery replays the same page, unless it changed.
        cursor().write_bytes(earlier)
        self.same(args)
        cursor().write_bytes(earlier)
        second = self.state / "outbox/garden-ci-00000000000000000002.json"
        kept = second.read_bytes()
        envelope = json.loads(kept)
        envelope["payload"]["events"] = envelope["payload"]["events"][:1]
        second.write_text(json.dumps(envelope))
        self.same(args)
        second.write_bytes(kept)
        # A damaged cursor, then a rescan while a delivery is pending.
        text = json.loads(cursor().read_text())
        cursor().write_text(json.dumps(dict(text, checksum="0" * 64)))
        self.same(args)
        text.pop("checksum")
        text["flush"] = dict(events=[], complete=False)
        encoded = json.dumps(text, sort_keys=True, separators=(",", ":")).encode()
        text["checksum"] = hashlib.sha256(encoded).hexdigest()
        cursor().write_text(json.dumps(text))
        self.same([*args, "--rescan"])
        # A cursor that one more field would take past 1 MiB.
        state = dict(sequence=1, known={str(10**9 + i): 1 for i in range((1 << 20) // 20)}, verified=False)

        def page(pad):
            s = dict(state, unchanged=dict(suffix="x" * pad, etag="y"))
            s["checksum"] = hashlib.sha256(json.dumps(s, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            return json.dumps(s, sort_keys=True, separators=(",", ":")).encode()

        pad = (1 << 20) - len(page(0)) - 10
        cursor().write_bytes(page(pad))
        self.assertLessEqual(len(page(pad)), 1 << 20)
        self.same(args)
        # Without its cursor the producer's first page conflicts with the one already sent.
        self.reset()
        self.same(args)
        self.reset()
        for p in (self.state / "outbox").glob("*"):
            p.unlink()
        (self.state / "outbox/garden-ci-00000000000000000001.json").symlink_to(self.state / "nowhere")
        self.same(args)
        self.reset()
        (self.state / "outbox/garden-ci-00000000000000000001.json").unlink()
        with open(self.state / "outbox/.json", "wb") as f:
            f.truncate(32 << 20)
        self.same(args)
        self.reset()
        (self.state / "outbox/.json").unlink()
        self.same([*args, "--rescan"])

    def test_record_into_the_enrolled_project(self):
        self.sample(runs=2, jobs=2)
        home = self.state / "home"
        env = dict(os.environ, PATH=self.path, MW_HOME=str(home))

        def rpc(op, **args):
            p = subprocess.run([self.inst / "bin/millwright", "rpc"], input=json.dumps(dict(schema=1, op=op, args=args)),
                               capture_output=True, text=True, env=env, timeout=300)
            answer = json.loads(p.stdout)
            self.assertTrue(answer["ok"], answer)
            return answer["result"]

        rpc("setup")
        src = self.work / "checkout"
        repo(src, {"readme": "sample"})
        url = "https://github.com/Sample/Garden.git"
        git(src, "remote", "add", "origin", url)
        source = dict(id=37, url=url, repo="Sample/Garden", private=True, branch="main",
                      commit=git(src, "rev-parse", "HEAD"))
        rpc("project.adopt", id="garden", repos={"web": str(src)},
            dependencies=dict(schema=1, sources=dict(web=source), relationships={}), policy={"static_only": True})
        self.same(["Sample/Garden", "--project", "garden", "--repository-id", "38", "--record"])
        self.same(["Sample/Garden", "--project", "elsewhere", "--repository-id", "37", "--record"])
        self.same(["SAMPLE/GARDEN", *GOOD, "--record"])
        self.reset()
        out = self.same(["Sample/Garden", *GOOD, "--record"])
        self.assertTrue(out["result"]["recorded"], out)
        self.assertTrue(self.measurements(self.state)["ci.job"], out)
        self.same(["Sample/Garden", *GOOD, "--record", "--rescan"])


if __name__ == "__main__":
    unittest.main()
