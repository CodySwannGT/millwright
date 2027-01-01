"""`millwright metrics page` in Rust against the script it replaced (#234).

The reference is the original `scripts/evidence_page.py`, kept in tests/reference and run under the
new command's name, so argparse lays out the same usage and help. Each case runs both with the
same key, options and standard input. Exit status and standard error must be identical, and a
signed page must carry the same payload (apart from its own signing time) under a signature the
public key verifies.
"""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unittest

from helper import BIN, ROOT, reproduced_python

PROG = "millwright metrics page"
# exec, not runpy: argparse names the program after argv[0] only when __main__ has no module spec.
RUN = ("import sys; sys.path[:0] = [sys.argv[1], sys.argv[2]]; ref = sys.argv[3]; "
       "sys.argv = [sys.argv[4], *sys.argv[5:]]; "
       "exec(compile(open(ref, 'rb').read(), ref, 'exec'), {'__name__': '__main__', '__file__': ref})")
H = lambda c: c * 64


def errors(text):
    """OpenSSL starts each error line with the thread's ID, which differs between processes."""
    return re.sub(r"(?m)^[0-9A-F]+:error:", "X:error:", text.decode())


def delivery(**change):
    row = dict(kind="delivery", at=1700000000, proof=H("a"), work=H("b"), release="r1",
               verify=dict(tree="c" * 40, artifact=H("d"), proof=H("e")),
               readback=dict(tree="c" * 40, artifact=H("d"), proof=H("f")),
               recovery=False, actor=None, human=None, cause=None, state="delivered")
    row.update(change)
    return row


def decision(**change):
    row = dict(kind="decision", at=1700000000, proof=H("1"), study="s1", design="agent", case=H("2"),
               truth="valid", baseline="allow", candidate="block")
    row.update(change)
    return row


class EvidenceEngines(unittest.TestCase):
    def setUp(self):
        python = reproduced_python()
        if python is None:
            self.fail("needs Python 3.14, the version the port reproduces: set MW_PYTHON314")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = dict(PATH=f"{python}:{os.environ['PATH']}", HOME=str(self.root), COLUMNS="80",
                        TMPDIR=str(self.root))
        self.key = self.root / "observer.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", str(self.key)], check=True,
                       capture_output=True)
        self.key.chmod(0o600)
        self.public = self.root / "observer.pub"
        subprocess.run(["openssl", "pkey", "-in", str(self.key), "-pubout", "-out", str(self.public)], check=True,
                       capture_output=True)

    def verify(self, envelope, public=None):
        msg, sig = self.root / "msg", self.root / "sig"
        payload = envelope["payload"]
        msg.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False))
        sig.write_bytes(base64.b64decode(envelope["signature"], validate=True))
        p = subprocess.run(["openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", str(public or self.public),
                            "-in", str(msg), "-sigfile", str(sig)], capture_output=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def case(self, *argv, events=None, raw=None, ok=None, public=None):
        stdin = raw if raw is not None else json.dumps([delivery(), decision()] if events is None else events).encode()
        args = [str(a) for a in argv]
        ref = subprocess.run(["python3", "-I", "-c", RUN, str(ROOT / "scripts"), str(ROOT / "engine"),
                              str(ROOT / "tests/reference/evidence_page.py"), PROG, *args], input=stdin,
                             capture_output=True, env=self.env, timeout=60)
        rs = subprocess.run([BIN, "metrics", "page", *args], input=stdin, capture_output=True, env=self.env,
                            timeout=60)
        self.assertEqual((rs.returncode, errors(rs.stderr)), (ref.returncode, errors(ref.stderr)), args)
        if ref.returncode or "-h" in args or "--help" in args:
            self.assertEqual(rs.stdout, ref.stdout, args)
        else:
            a, b = json.loads(ref.stdout), json.loads(rs.stdout)
            for page in (a, b):
                self.verify(page["envelope"], public)
                self.assertLessEqual(abs(page["envelope"]["payload"]["at"] - time.time()), 60)
            self.assertEqual(rs.stdout.decode().count(","), ref.stdout.decode().count(","))
            b["envelope"]["payload"]["at"] = a["envelope"]["payload"]["at"]
            for page in (a, b):
                del page["envelope"]["signature"]
            self.assertEqual(b, a, args)
        if ok is not None:
            self.assertEqual(ref.returncode == 0, ok, (args, ref.stderr))
        return ref

    def base(self, sequence="1", prior=None, key=None, **change):
        args = dict(key=key or self.key, project="garden", producer="release-audit", recipient="inst-1",
                    sequence=sequence)
        args.update(change)
        out = []
        for k, v in args.items():
            if v is not None:
                out += ["--" + k, v]
        if prior is not None:
            out += ["--prior", prior]
        return out

    def test_pages(self):
        self.case(*self.base(), "--complete", ok=True)
        self.case(*self.base("2", H("a")), ok=True)
        self.case(*self.base(), events=[], ok=True)
        self.case(*self.base(), events=[delivery(state="reversed", recovery=True, actor="human", human=True,
                                                 cause="rollback")], ok=True)
        for sequence in ("+2", " 3 ", "1_0", "\u0663", "0002", str(10 ** 50), "-1", "0"):
            self.case(*self.base(sequence, H("a")))
        self.case(*self.base("2"), ok=False)
        self.case(*self.base("1", H("a")), ok=False)
        self.case(*self.base("2", "A" * 64), ok=False)
        self.case(*self.base("2", H("a") + "\n"), ok=False)
        for change in (dict(project="../x"), dict(producer="a b"), dict(recipient=""), dict(project="\u00e9")):
            self.case(*self.base(**change), ok=False)

    def test_events(self):
        for events in ({}, [1], [delivery()] * 100, [delivery()] * 101, [delivery(at=int(time.time()) + 3600)],
                       [delivery(at=0)], [delivery(at=1.5)], [delivery(extra=1)], [decision(design="x")],
                       [delivery(human=1)], [delivery(verify=dict(tree="c" * 40, artifact=H("d"), proof=H("f")))],
                       [decision(), "x"], [delivery(release="\u00e9")]):
            self.case(*self.base(), events=events)
        for raw in (b"not json", b"", b'[{"kind":"decision","kind":"decision"}]',
                    json.dumps([decision()]).encode()[:-2] + b', "study": "s1"}]', b"[NaN]",
                    b'[{"at":' + b"9" * 5000 + b"}]", b'["\\ud800"]', b"[" * 100000 + b"]" * 100000,
                    b" " * 262145, json.dumps([decision()]).encode() + b" " * 262100,
                    b"\xef\xbb\xbf" + json.dumps([decision()]).encode(),
                    json.dumps([decision()]).encode("utf-16")):
            self.case(*self.base(), raw=raw)

    def test_keys(self):
        self.case(*self.base(key="observer.pem"), ok=False)
        self.case(*self.base(key=self.root / "missing.pem"), ok=False)
        self.case(*self.base(key=str(self.key) + "/"), ok=True)  # pathlib drops the slash
        self.case(*self.base(key=str(self.root) + "//observer.pem"), ok=True)
        link = self.root / "link.pem"
        link.symlink_to(self.key)
        self.case(*self.base(key=link), ok=False)
        self.key.chmod(0o640)
        self.case(*self.base(), ok=False)
        self.key.chmod(0o600)
        os.link(self.key, self.root / "second.pem")
        self.case(*self.base(), ok=False)
        (self.root / "second.pem").unlink()
        rsa = self.root / "rsa.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out",
                        str(rsa)], check=True, capture_output=True)
        rsa.chmod(0o600)
        subprocess.run(["openssl", "pkey", "-in", str(rsa), "-pubout", "-out", str(self.root / "rsa.pub")],
                       check=True, capture_output=True)
        # Whether `pkeyutl -rawin` signs with RSA depends on the OpenSSL version; both engines run it.
        self.case(*self.base(key=rsa), public=self.root / "rsa.pub")
        garbage = self.root / "garbage.pem"
        # Split, so the self-development check on this checkout does not read it as a key.
        garbage.write_text("-----BEGIN " + "PRIVATE KEY-----\nAAAA\n-----END " + "PRIVATE KEY-----\n")
        garbage.chmod(0o600)
        self.case(*self.base(key=garbage), ok=False)
        self.case(*self.base(key=self.root), ok=False)

    def test_usage(self):
        self.case("-h")
        self.case("--help")
        self.case(*self.base(), "--complete", "-h")
        for argv in ([], self.base()[2:], self.base("x"), [*self.base(), "--complete=1"], [*self.base(), "extra"],
                     [*self.base(), "--other", "1"], [*self.base()[:-1]]):
            ref = subprocess.run(["python3", "-I", "-c", RUN, str(ROOT / "scripts"), str(ROOT / "engine"),
                                  str(ROOT / "tests/reference/evidence_page.py"), PROG, *map(str, argv)],
                                 capture_output=True, env=self.env, timeout=60)
            rs = subprocess.run([BIN, "metrics", "page", *map(str, argv)], capture_output=True, env=self.env,
                                timeout=60)
            # The usage matches; the message names no argument (see src/evidence.rs).
            self.assertEqual((rs.returncode, rs.stdout), (ref.returncode, ref.stdout), argv)
            self.assertEqual(rs.stderr.decode().split(PROG + ": error:")[0],
                             ref.stderr.decode().split(PROG + ": error:")[0], argv)
        # Abbreviations are not taken (the script's argparse took them).
        rs = subprocess.run([BIN, "metrics", "page", *[a.replace("--project", "--proj") for a in
                                                       map(str, self.base())]], capture_output=True, env=self.env)
        self.assertEqual(rs.returncode, 2)

    def test_shim(self):
        """The old script now runs the binary."""
        script = subprocess.run(["python3", "-I", "-B", str(ROOT / "scripts/evidence_page.py"), *map(str, self.base())],
                                input=json.dumps([decision()]).encode(), capture_output=True, env=self.env)
        if (ROOT / "bin/millwright").is_file() or Path(BIN).resolve() == (ROOT / "target/release/millwright").resolve():
            self.assertEqual(script.returncode, 0, script.stderr)
            self.verify(json.loads(script.stdout)["envelope"])


if __name__ == "__main__":
    unittest.main()
