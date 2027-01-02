"""`millwright review` in Rust against its Python engine (#234).

The reference is `scripts/reviewer.py`, which the command runs when the operator chooses Python, run under the
command's name, so argparse lays out the same usage and help. Each case runs both with the same
arguments and files and compares exit status, standard output and standard error. Ed25519
signatures are deterministic, so a signed record must match byte for byte. For a usage error
only the usage lines must match (see src/review.rs).
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from helper import BIN, ROOT, entries_on, reproduced_python

PROG = "millwright review"
# exec, not runpy: argparse names the program after argv[0] only when __main__ has no module spec.
RUN = ("import sys; sys.path[:0] = [sys.argv[1]]; ref = sys.argv[2]; "
       "sys.argv = [sys.argv[3], *sys.argv[4:]]; "
       "exec(compile(open(ref, 'rb').read(), ref, 'exec'), {'__name__': '__main__', '__file__': ref})")
REFERENCE = ROOT / "scripts/reviewer.py"


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(obj):
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


def packet(scope, rules, diffs):
    files = {path: hashlib.sha256(text.encode()).hexdigest() for path, text in diffs.items()}
    bound = dict(scope, files=files, rules=digest(rules))
    return dict(scope=bound, request=digest(bound), rules=rules, diffs=diffs)


PIN = "a" * 40
SCOPE = dict(purpose="millwright-code-review-v1", provider="codex", effort="high", subject="reviewer",
             pins=dict(web=PIN), candidate="C1")
RULES = {"web/AGENTS.md": "Check examples.\n"}
DIFFS = {"web/guide.md": "-before\n+after\n", "web/\u00e9t\u00e9.md": "+\u2603 \U0001f600\n"}


class ReviewEngines(unittest.TestCase):
    def setUp(self):
        python = reproduced_python()
        if python is None:
            self.fail("needs Python 3.14, the version the port reproduces: set MW_PYTHON314")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = dict(PATH=f"{python}:{os.environ['PATH']}", HOME=str(self.root), COLUMNS="80",
                        TMPDIR=str(self.root), GIT_CONFIG_NOSYSTEM="1")
        self.key = self.root / "reviewer.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", str(self.key)], check=True,
                       capture_output=True)
        self.key.chmod(0o600)
        self.count = 0

    def file(self, content):
        self.count += 1
        path = self.root / f"doc{self.count}.json"
        path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
        return str(path)

    def both(self, *args):
        args = [str(a) for a in args]
        ref = subprocess.run(["python3", "-I", "-c", RUN, str(ROOT / "engine"), str(REFERENCE), PROG, *args],
                             capture_output=True, env=self.env, timeout=120)
        rs = subprocess.run([BIN, "review", *args], capture_output=True, env=self.env, timeout=120)
        return ref, rs

    def case(self, *args, code=None, refused=False):
        ref, rs = self.both(*args)
        # Before its landing stage `millwright review` runs the script, which takes these values.
        if refused and "review" in entries_on():
            # Values serde cannot hold exactly: both refuse, the binary as invalid_review_input.
            self.assertEqual((ref.returncode, ref.stdout, rs.returncode, rs.stdout, rs.stderr),
                             (1, b"", 1, b"", b"invalid_review_input\n"), args)
            return None
        if ref.returncode == 2:
            self.assertEqual((rs.returncode, rs.stdout), (2, ref.stdout), args)
            self.assertEqual(rs.stderr.decode().split(PROG)[:2], ref.stderr.decode().split(PROG)[:2], args)
        else:
            self.assertEqual((rs.returncode, rs.stdout.decode(), rs.stderr.decode()),
                             (ref.returncode, ref.stdout.decode(), ref.stderr.decode()), args)
        if code is not None:
            self.assertEqual(ref.stderr.decode().strip() if ref.returncode else "ok", code, (args, ref.stderr))
        return json.loads(ref.stdout) if ref.returncode == 0 and ref.stdout.startswith(b"{") else None

    def test_prompt(self):
        good = packet(SCOPE, RULES, DIFFS)
        self.case("prompt", self.file(good), code="ok")
        self.case("prompt", self.file(dict(ok=True, result=good)), code="ok")
        self.case("prompt", self.file(dict(ok=1, result=good)))
        self.case("prompt", self.file(dict(ok=True)))
        for rules in ([1, 10 ** 30, -0.0, 1.10, 1e16, "\ud800", {"b": [], "a": None}], 5, None):
            self.case("prompt", self.file(packet(SCOPE, rules, DIFFS)), code="ok")
        changed = [dict(good, request="0" * 64), dict(good, extra=1),
                   dict(good, scope=dict(good["scope"], files={})), dict(good, scope=dict(good["scope"], rules="x")),
                   dict(good, scope={k: v for k, v in good["scope"].items() if k != "files"}),
                   dict(good, scope=[["purpose", "x"], "ab", {"c": 1, "d": 2}]), dict(good, scope=""),
                   dict(good, scope="ab"), dict(good, scope=[[1, 2]]), dict(good, scope=[[[1], 2]]),
                   dict(good, scope=5), dict(good, scope=None), dict(good, diffs={}), dict(good, diffs=[]),
                   dict(good, diffs={"a": 1}), dict(good, diffs={"a": "\ud800"}), [good], "text",
                   packet(SCOPE, RULES, {f"f{i}": "x" for i in range(257)}),
                   packet(SCOPE, RULES, {"big": "x" * (1 << 20)}),
                   packet({k: v for k, v in SCOPE.items() if k != "provider"}, RULES, DIFFS),
                   packet(SCOPE, RULES, DIFFS) | {"rules": {"changed": True}}]
        for doc in changed:
            self.case("prompt", self.file(doc))
        self.case("prompt", self.file(json.dumps(good).encode()[:-1] + b',"request":"x"}'), code="duplicate_field")
        nan = json.dumps(good).replace('"Check examples.\\n"', "NaN").encode()
        self.case("prompt", self.file(nan))
        for raw in (b"", b"{", b"\xef\xbb\xbf" + json.dumps(good).encode(), json.dumps(good).encode("utf-16"),
                    b" " * (2 << 20) + b"{}", b"[" * 5000 + b"]" * 5000):
            self.case("prompt", self.file(raw))
        self.case("prompt", self.root / "missing.json")
        self.case("prompt", self.root)

    def data(self, doc, **change):
        scope = doc["scope"]
        row = dict(request=doc["request"], provider=scope["provider"], effort=scope["effort"], pins=scope["pins"],
                   coverage=scope["files"], verdict="approved", findings=[])
        row.update(change)
        return row

    def test_attest(self):
        doc = packet(SCOPE, RULES, DIFFS)
        pkt = self.file(doc)
        attest = lambda report, *extra, subject="reviewer", key=self.key, code=None, refused=False: self.case(
            "attest", pkt, self.file(report), "--provider", "codex", "--subject", subject, "--key", key, *extra,
            code=code, refused=refused)
        attest(self.data(doc), "--reference", "run-1", code="ok")
        attest(self.data(doc, reference="run-1"), "--reference", "run-1", code="ok")
        attest(self.data(doc, reference="run-2"), "--reference", "run-1", code="wrong_reference")
        attest(self.data(doc), code="wrong_reference")
        attest(self.data(doc), "--reference", "", code="wrong_reference")
        attest([1], "--reference", "run-1")
        attest(self.data(doc), "--reference", "bad ref")
        finding = dict(path="web/guide.md", line=3, summary="Wrong word")
        attest(self.data(doc, verdict="changes_requested", findings=[finding]), "--reference", "r", code="ok")
        for bad in (dict(finding, line=0), dict(finding, line=True), dict(finding, line=2 ** 31),
                    dict(finding, line=1.0), dict(finding, path="other"), dict(finding, summary=" "),
                    dict(finding, summary="a\nb"), dict(finding, summary="x" * 1001), dict(finding, extra=1)):
            attest(self.data(doc, verdict="changes_requested", findings=[bad]), "--reference", "r")
        for bad in (dict(finding, summary="\ud800"), dict(finding, line=10 ** 30)):
            attest(self.data(doc, verdict="changes_requested", findings=[bad]), "--reference", "r", refused=True)
        attest(self.data(doc, verdict="changes_requested"), "--reference", "r")
        attest(self.data(doc, extra=1), "--reference", "r")
        attest(self.data(doc, pins={"web": 10 ** 30}), "--reference", "r", refused=True)
        attest(self.data(doc, findings=[finding] * 65, verdict="changes_requested"), "--reference", "r")
        secret = "-----BEGIN " + "PRIVATE KEY-----"
        attest(self.data(doc, verdict="changes_requested", findings=[dict(finding, summary=secret)]),
               "--reference", "r")
        self.case("attest", pkt, self.file(self.data(doc)), "--provider", "claude", "--subject", "reviewer",
                  "--key", self.key, "--reference", "r", code="wrong_reviewer")
        self.case("attest", pkt, self.file(self.data(doc)), "--provider", "codex", "--subject", "other",
                  "--key", self.key, "--reference", "r", code="wrong_reviewer")
        other = self.file(packet(dict(SCOPE, purpose="other"), RULES, DIFFS))
        self.case("attest", other, self.file(self.data(doc)), "--provider", "codex", "--subject", "reviewer",
                  "--key", self.key, "--reference", "r", code="wrong_reviewer")
        nocandidate = packet({k: v for k, v in SCOPE.items() if k != "candidate"}, RULES, DIFFS)
        self.case("attest", self.file(nocandidate), self.file(self.data(nocandidate)), "--provider", "codex",
                  "--subject", "reviewer", "--key", self.key, "--reference", "r")
        # Keys.
        report = self.data(doc)
        self.key.chmod(0o640)
        attest(report, "--reference", "r", code="private_key_permissions")
        self.key.chmod(0o600)
        link = self.root / "link.pem"
        link.symlink_to(self.key)
        attest(report, "--reference", "r", key=link, code="private_key_permissions")
        attest(report, "--reference", "r", key=self.root / "missing.pem")
        rsa = self.root / "rsa.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out",
                        str(rsa)], check=True, capture_output=True)
        rsa.chmod(0o600)
        attest(report, "--reference", "r", key=rsa)
        garbage = self.root / "garbage.pem"
        # Split, so the self-development check on this checkout does not read it as a key.
        garbage.write_text("-----BEGIN " + "PRIVATE KEY-----\nAAAA\n-----END " + "PRIVATE KEY-----\n")
        garbage.chmod(0o600)
        attest(report, "--reference", "r", key=garbage, code="sign_failed")

    def test_github(self):
        doc = packet(dict(SCOPE, subject="github-42"), RULES, DIFFS)
        pkt = self.file(doc)

        def review(body=None, **change):
            row = dict(user=dict(id=42), id=7, commit_id=PIN, state="APPROVED",
                       body=json.dumps(self.data(doc) if body is None else body))
            row.update(change)
            return row

        def attest(report, code=None):
            return self.case("attest", pkt, self.file(report), "--provider", "codex", "--subject", "github-42",
                             "--key", self.key, code=code)
        attest(review(), code="ok")
        finding = dict(path="web/guide.md", line=3, summary="Wrong word")
        attest(review(self.data(doc, verdict="changes_requested", findings=[finding]), state="CHANGES_REQUESTED"),
               code="ok")
        attest(review(self.data(doc, reference="github/7")), code="ok")
        for change in (dict(user=dict(id=True)), dict(user=dict(id=43)), dict(user=dict(id=42.0)), dict(id=0),
                       dict(id="7"), dict(commit_id="b" * 40), dict(state="approved"), dict(user=[42]),
                       dict(body=5), dict(body="{"), dict(body="[1]"), dict(body="\ufeff{}")):
            attest(review(**change))
        attest(review(self.data(doc, reference="github/8")), code="wrong_github_review")
        attest([1])
        attest({k: v for k, v in review().items() if k != "commit_id"})
        attest(dict(review(), body=json.dumps(self.data(doc))[:-1] + ',"verdict":"approved"}'),
               code="duplicate_field")
        two = packet(dict(SCOPE, subject="github-42", pins=dict(web=PIN, api=PIN)), RULES, DIFFS)
        self.case("attest", self.file(two), self.file(review()), "--provider", "codex", "--subject", "github-42",
                  "--key", self.key, code="wrong_github_review")
        listed = packet(dict(SCOPE, subject="github-42", pins=[PIN]), RULES, DIFFS)
        self.case("attest", self.file(listed), self.file(review()), "--provider", "codex",
                  "--subject", "github-42", "--key", self.key)

    def repo(self):
        repo = self.root / "repo"
        run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True,
                                        env=dict(self.env, GIT_AUTHOR_NAME="a", GIT_AUTHOR_EMAIL="a@example.com",
                                                 GIT_COMMITTER_NAME="a", GIT_COMMITTER_EMAIL="a@example.com",
                                                 GIT_AUTHOR_DATE="2026-01-01T00:00:00Z",
                                                 GIT_COMMITTER_DATE="2026-01-01T00:00:00Z"))
        repo.mkdir()
        run("init", "-q", "-b", "main")
        (repo / "AGENTS.md").write_text("Check examples.\n")
        (repo / "guide.md").write_text("before\n")
        run("add", "-A")
        run("commit", "-q", "-m", "base")
        base = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        (repo / "guide.md").write_text("after\n")
        (repo / "n\u00e9w.md").write_text("\u2603\n")
        run("add", "-A")
        run("commit", "-q", "-m", "head")
        head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        return repo, base, head

    def test_history_and_score(self):
        repo, base, head = self.repo()
        doc = self.case("history", repo, base, head, "--provider", "codex", "--effort", "high", code="ok")
        self.case("history", repo, head, base, "--provider", "codex", "--effort", "high", code="invalid_range")
        self.case("history", repo, base, base, "--provider", "codex", "--effort", "high", code="invalid_range")
        self.case("history", repo, "x" * 40, head, "--provider", "codex", "--effort", "high", code="invalid_commit")
        self.case("history", repo, base, head, "--provider", "bad id", "--effort", "high", code="invalid_id")
        self.case("history", self.root / "none", base, head, "--provider", "codex", "--effort", "high")
        finding = dict(path=next(iter(doc["scope"]["files"])), line=1, summary="Wrong word")
        data = self.data(doc, verdict="changes_requested", findings=[finding], reference="r")
        key = digest(finding)
        case = dict(base=base, head=head, defects={"d1": finding["path"]})
        arm = dict(provider="codex", effort="high", runs={head: dict(data=data, matches={key: "d1"})})
        study = lambda **change: self.file(dict(dict(cases=[case], arms=[arm]), **change))
        self.case("score", repo, study(), code="ok")
        self.case("score", repo, study(note=[10 ** 30, "\ud800", {"\udc00": -0.0}]), code="ok")
        self.case("score", repo, study(note=float("nan")))
        raw = json.dumps(dict(cases=[case], arms=[arm], note=0)).replace('"note": 0', '"note": 1e400')
        self.case("score", repo, self.file(raw.encode()))
        self.case("prompt", self.file(json.dumps(packet(SCOPE, RULES, DIFFS)).replace(
            '"Check examples.\\n"', "-1e400").encode()))
        self.case("score", repo, study(arms=[dict(arm, runs={head: None})]), code="ok")
        self.case("score", repo, study(arms=[dict(arm, runs={head: dict(data=data, matches={key: None})})]),
                  code="ok")
        self.case("score", repo, study(arms=[arm, arm]), code="unpaired_review")
        self.case("score", repo, study(arms=[dict(arm, runs={})]), code="unpaired_review")
        self.case("score", repo, study(arms=[dict(arm, runs={head: dict(data=data, matches={})})]),
                  code="unadjudicated_review")
        self.case("score", repo, study(arms=[dict(arm, runs={head: dict(data=data, matches={key: "d2"})})]),
                  code="invalid_match")
        self.case("score", repo, study(cases=[dict(case, defects={"d1": "other"})]), code="invalid_label")
        self.case("score", repo, study(cases=[dict(case, defects={})]), code="invalid_study")
        self.case("score", repo, study(cases=[case, case]), code="invalid_study")
        self.case("score", repo, study(cases=[]), code="invalid_study")
        self.case("score", repo, study(cases=[dict(case, head=10 ** 30)]))
        self.case("score", repo, study(cases=[dict(case, head=[1])]))
        self.case("score", repo, study(arms=[dict(arm, provider=["x"])]))
        self.case("score", repo, self.file([1]))

    def test_usage(self):
        for args in (["prompt", "-h"], ["attest", "--help"], ["history", "-h"], ["score", "-h"]):
            self.case(*args)
        doc = self.file(packet(SCOPE, RULES, DIFFS))
        for args in (["prompt"], ["prompt", doc, "extra"], ["prompt", "--", doc], ["prompt", "--x", doc],
                     ["attest", doc, doc, "--provider", "codex", "--subject", "s"],
                     ["attest", doc, "--provider", "codex", doc, "--subject", "s", "--key", "k", "--reference", "r"],
                     ["history", "r", "b", "h", "--provider", "p", "--effort", "max"],
                     ["history", "r", "b", "--provider", "p", "--effort", "high"], ["score", "r"]):
            self.case(*args)
        # Abbreviations are not taken (the script's argparse took them).
        ref, rs = self.both("history", "r", "b", "h", "--prov", "p", "--effort", "high")
        if "review" in entries_on():
            self.assertEqual(rs.returncode, 2)
        else:
            self.assertEqual((rs.returncode, rs.stdout), (ref.returncode, ref.stdout))

    def test_shim(self):
        """The old script now runs the binary, and keeps its own top-level usage."""
        doc = self.file(packet(SCOPE, RULES, DIFFS))
        run = lambda *a: subprocess.run(["python3", "-I", "-B", str(ROOT / "scripts/reviewer.py"), *a],
                                        capture_output=True, env=self.env)
        self.assertEqual(run().returncode, 2)
        self.assertEqual(run("other").returncode, 2)
        self.assertEqual(run("-h").returncode, 0)
        if (ROOT / "bin/millwright").is_file() or Path(BIN).resolve() == (ROOT / "target/release/millwright").resolve():
            self.assertEqual(run("prompt", doc).stdout, self.both("prompt", doc)[1].stdout)


if __name__ == "__main__":
    unittest.main()
