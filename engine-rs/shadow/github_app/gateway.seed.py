"""Operator gateway directories and bindings for gateway.jsonl. Synthetic certificates from the local
`openssl`; no network beyond loopback. Starts engine-rs/shadow/github_app/gateway.py detached (it
exits once no connection has come for 120 seconds); both twins copy this home and share the
gateway's ports and directories, which sit outside the home as the operator's do.

Each binding's operation picks the gateway's scripted reply (see gateway.py). No reply carries a
usable token, so no request ever goes on to GitHub.
"""
import json
import os
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "engine"))
from core import Context  # noqa: E402
import github_app  # noqa: E402

work = Path(os.path.realpath(tempfile.mkdtemp(prefix="mw-shadow-gateway-")))
certs = work / "certs"
certs.mkdir(mode=0o700)


def run(*args):
    subprocess.run(["openssl", *args], check=True, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# No default extensions: OpenSSL 3 and later mark a `req -x509` certificate as a CA, which Rust
# leaves to Python (github_app::reproducible_pin), and LibreSSL does not. Each certificate then has
# the same shape under either, and only what a case adds.
plain = certs / "plain.cnf"
plain.write_text("[req]\ndistinguished_name = dn\nx509_extensions = ext\n[dn]\n[ext]\n")


def make(name, subject, *extra):
    run("req", "-config", str(plain), "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
        "-sha256", "-subj", "/CN=" + subject, "-keyout", str(certs / (name + ".key")),
        "-out", str(certs / (name + ".pem")), *extra)


def expired(name, subject, *extra):
    """A certificate that expired in 2021. `req` sets past dates only from OpenSSL 3.4 (`-not_before`), so
    `ca -selfsign` signs the request with its own key and dates, adding no extension but the request's."""
    ca = certs / "ca"
    ca.mkdir(mode=0o700)
    (ca / "index.txt").write_text("")
    (ca / "serial").write_text("01\n")
    (ca / "ca.cnf").write_text(
        f"[ca]\ndefault_ca = d\n[d]\ndatabase = {ca / 'index.txt'}\nnew_certs_dir = {ca}\nserial = {ca / 'serial'}\n"
        "default_md = sha256\npolicy = p\ncopy_extensions = copy\nunique_subject = no\nx509_extensions = ext\n"
        "[p]\ncommonName = supplied\n[ext]\n")
    key, request = certs / (name + ".key"), ca / (name + ".csr")
    run("req", "-config", str(plain), "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
        "-sha256", "-subj", "/CN=" + subject, "-keyout", str(key), "-out", str(request), *extra)
    run("ca", "-batch", "-config", str(ca / "ca.cnf"), "-selfsign", "-keyfile", str(key), "-in", str(request),
        "-startdate", "20200101000000Z", "-enddate", "20210101000000Z", "-notext", "-out", str(certs / (name + ".pem")))


make("server", "gateway", "-days", "30", "-addext", "subjectAltName=IP:127.0.0.1")
expired("expired", "gateway", "-addext", "subjectAltName=IP:127.0.0.1")
make("named", "gateway", "-days", "30", "-addext", "subjectAltName=DNS:localhost")
make("other", "gateway", "-days", "30", "-addext", "subjectAltName=IP:127.0.0.1")
# The controller's identity, as gateway_remote.identity makes it (RSA, client authentication only).
run("req", "-newkey", "rsa:2048", "-nodes", "-x509", "-sha256", "-days", "30", "-subj", "/CN=millwright-client-shadow",
    "-addext", "basicConstraints=critical,CA:FALSE", "-addext", "extendedKeyUsage=clientAuth",
    "-keyout", str(certs / "client.key"), "-out", str(certs / "client.pem"))

gateway = subprocess.Popen(
    [sys.executable, "-I", "-B", str(Path(__file__).with_name("gateway.py")), str(certs), "120"],
    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
)
good, expired, named = map(int, gateway.stdout.readline().split())
gateway.stdout.close()


def canonical_pem(name):
    return ssl.DER_cert_to_PEM_cert(ssl.PEM_cert_to_DER_cert((certs / (name + ".pem")).read_text()))


def private(path, data, mode=0o600):
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    os.chmod(path, mode)


def operator(name, port=None, pin="server", mode=0o700, key=True, config=None, raw=None):
    """One operator directory: gateway.json, client.pem and client.key."""
    directory = work / name
    directory.mkdir(mode=0o700)
    config = config if config is not None else dict(
        kind="mtls", address="127.0.0.1", port=port or good, certificate=canonical_pem(pin),
        subject="controller-1")
    private(directory / "gateway.json", raw if raw is not None else json.dumps(config))
    private(directory / "client.pem", (certs / "client.pem").read_bytes())
    if key:
        private(directory / "client.key", (certs / "client.key").read_bytes())
    os.chmod(directory, mode)
    return directory / "gateway.json"


paths = dict(
    good=operator("good"),
    expired=operator("expired", port=expired, pin="expired"),
    named=operator("named", port=named, pin="named"),
    pinned=operator("pinned", pin="other"),
    nokey=operator("nokey", key=False),
    shared=operator("shared", mode=0o750),
    public=operator("public", config=dict(kind="mtls", address="8.8.8.8", port=good,
                                          certificate=canonical_pem("server"), subject="controller-1")),
    leading=operator("leading", config=dict(kind="mtls", address="127.0.0.01", port=good,
                                            certificate=canonical_pem("server"), subject="controller-1")),
    job=operator("job", config=dict(kind="github", address="127.0.0.1", port=good,
                                    certificate=canonical_pem("server"), subject="controller-1")),
    extra=operator("extra", config=dict(kind="mtls", address="127.0.0.1", port=good, certificate=canonical_pem("server"),
                                        subject="controller-1", note="x")),
    duplicate=operator("duplicate", raw='{"kind":"mtls","kind":"mtls"}'),
    badsubject=operator("badsubject", config=dict(kind="mtls", address="127.0.0.1", port=good,
                                                  certificate=canonical_pem("server"), subject="../x")),
    crlf=operator("crlf", config=dict(kind="mtls", address="127.0.0.1", port=good,
                                      certificate=canonical_pem("server").replace("\n", "\r\n"),
                                      subject="controller-1")),
    listed=operator("listed", raw="[1, 2]"),
)

home = Path(os.environ["MW_HOME"]).resolve()
c = Context(home, "seed")
base = "/nonexistent-mw-fixture"
source = dict(repo="octo/widgets", url="https://github.com/octo/widgets.git", branch="main", id=42)
c.put("project", "demo", dict(project="demo", branch="main", policy={}, issue_ownership="shared",
                              repos={"app": base + "/repos/app.git"}, mirrors={"app": base + "/mirrors/app.git"},
                              dependencies={"sources": {"app": source}}))
permissions = {"contents": "read", "pull_requests": "read", "checks": "read", "statuses": "read"}


def identity(path):
    try:
        return github_app.gateway(path)
    except Exception:
        return None


def app(ident, path, operation, **k):
    c.put("github_app", ident, dict(dict(
        id=ident, project="demo", repo="app", branch="main",
        github=dict(app_id=7, installation_id=8, repository_id=42, repository="octo/widgets",
                    permissions=permissions),
        repository="octo/widgets", repository_id=42, operation=operation, actions=["checks"],
        gateway=str(path), enabled=True, identity=identity(path)), **k))


for operation in ("expiring", "expiring-zero", "denied", "ok-one", "soon", "late", "float", "bool", "spaced",
                  "empty-token", "no-token", "list-result", "list", "duplicate", "garbage", "unterminated",
                  "nothing"):
    app("gh-" + operation, paths["good"], operation)
for name in ("expired", "named", "pinned", "nokey", "shared", "public", "leading", "job", "extra", "duplicate",
             "badsubject", "crlf", "listed"):
    app("gh-dir-" + name, paths[name], "expiring")
app("gh-changed", paths["good"], "expiring", identity="0" * 64)
app("gh-noidentity", paths["good"], "expiring", identity=None)
c.unlock()
c.close()
