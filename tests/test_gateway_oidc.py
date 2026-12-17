"""Local RSA issuer keys. Exercise verification, including real signatures, without any GitHub credentials."""

import base64
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from helper import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import gateway_oidc as oidc

AUDIENCE = "urn:millwright:forge:garden:coverage"
REFERENCE = "refs/heads/main"
WORKFLOW = "garden/api/.github/workflows/read.yml@" + REFERENCE
POLICY = dict(kind="github", audience=AUDIENCE, claims=dict(
    repository="garden/api", repository_id="12345", repository_owner_id="67890", ref=REFERENCE,
    event_name="push", workflow_ref=WORKFLOW, workflow_sha="a"*40, repository_visibility="private",
    runner_environment="github-hosted"))
HEADER = dict(alg="RS256", kid="first", typ="JWT")
SUBJECT = "repo:garden/api:ref:" + REFERENCE
IMMUTABLE = "repo:garden@67890/api@12345:ref:" + REFERENCE


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def packed(value):
    return b64(value if isinstance(value, bytes) else json.dumps(value).encode())


class GithubOIDC(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.path = Path(temp.name)
        cls.keys = []
        for kid in ("first", "second"):
            file = cls.path / kid
            subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
                            "-out", file], capture_output=True, check=True)
            raw = subprocess.check_output(["openssl", "rsa", "-in", file, "-modulus", "-noout"])
            n = bytes.fromhex(raw.decode().split("=")[1])
            cls.keys.append(dict(kid=kid, use="sig", kty="RSA", alg="RS256", n=b64(n), e="AQAB"))

    def setUp(self):
        self.dbpath = self.path / (self._testMethodName + ".sqlite")
        self.db = sqlite3.connect(self.dbpath)
        self.addCleanup(self.db.close)
        self.now = now = int(time.time())
        self.claims = dict(POLICY["claims"], repository_owner="garden", iss=oidc.ISSUER, aud=AUDIENCE,
                           sub=SUBJECT, jti="a-private-nonce", run_id="345", run_attempt="1",
                           nbf=now-610, iat=now-10, exp=now+290, head_ref="", base_ref="")
        for name, value in (("_keys", {}), ("_expires", 0), ("_retry", 0)):
            self.enterContext(patch.object(oidc, name, value))
        self.fetch = self.enterContext(patch.object(oidc, "_fetch", return_value=self.keys[:1]))

    def signed(self, payload=None, header=HEADER, kid="first", **changes):
        data = packed(header) + "." + packed(payload if payload is not None else dict(self.claims, **changes))
        sig = subprocess.check_output(["openssl", "dgst", "-sha256", "-sign", self.path / kid],
                                      input=data.encode())
        return data + "." + b64(sig)

    def reject(self, token):
        with self.assertRaisesRegex(oidc.Invalid, "^github_oidc_denied$"):
            oidc.verify(token, POLICY, self.db)
        self.assertFalse(self.db.in_transaction)

    def test_signature_and_single_use_survive_restart(self):
        token = self.signed()
        self.reject(self.signed(kid="second"))
        self.reject(token.rsplit(".", 1)[0] + "." + b64(b"x"*256))
        self.assertEqual(oidc.verify(token, POLICY, self.db), "github:12345:345:1")
        self.reject(token)
        self.db.close()
        self.db = sqlite3.connect(self.dbpath, isolation_level=None)
        self.addCleanup(self.db.close)
        self.reject(self.signed(run_attempt="2"))
        self.assertEqual(oidc.verify(self.signed(jti="next", run_attempt="2", sub=IMMUTABLE),
                                     POLICY, self.db), "github:12345:345:2")
        self.assertEqual(self.db.execute("select count(*) from oidc_used").fetchone(), (2,))
        self.assertNotIn(b"a-private-nonce", self.dbpath.read_bytes())
        self.fetch.assert_called_once()

    def test_replay_race_and_failure_to_commit(self):
        self.db.execute("BEGIN")
        with self.assertRaises(oidc.Invalid):
            oidc.verify(self.signed(), POLICY, self.db)
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        # Prime issuer keys, then deliver one signed request over two connections.
        oidc.verify(self.signed(jti="prime"), POLICY, self.db)
        token = self.signed()

        def submit(_):
            db = sqlite3.connect(self.dbpath, isolation_level=None)
            try:
                return oidc.verify(token, POLICY, db)
            except oidc.Invalid as exc:
                return str(exc)
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(submit, range(2)), ["github:12345:345:1", "github_oidc_denied"])
        self.db.execute("PRAGMA query_only=ON")
        self.reject(self.signed(jti="unrecordable"))

    def test_wrong_scope_and_lifetime(self):
        now = self.now
        for changes in [
            dict(iss="https://invalid.example"), dict(aud="another"), dict(aud=[AUDIENCE]),
            dict(sub=IMMUTABLE.replace("12345", "12346")), dict(sub="repo:garden/api:pull_request"),
            dict(repository_owner="other"), dict(repository_id=12345), dict(repository_owner_id="11"),
            dict(repository="garden/other"), dict(ref="refs/pull/1/merge"),
            dict(event_name="pull_request_target"), dict(event_name="dynamic"), dict(head_ref="untrusted"),
            dict(workflow_ref=WORKFLOW.replace("read", "other")), dict(workflow_sha="b"*40),
            dict(repository_visibility="public"), dict(runner_environment="self-hosted"),
            dict(job_workflow_ref=WORKFLOW, job_workflow_sha="d"*40), dict(environment="prod"),
            dict(iat=now+30), dict(exp=now), dict(exp=now+600), dict(nbf=now+60),
            dict(iat=True), dict(iat=float(now)), dict(jti=None), dict(jti=""), dict(run_id="not-safe")]:
            with self.subTest(keys=list(changes)):
                self.reject(self.signed(**changes))
        for field in ("iss", "aud", "sub", "jti", "nbf", "exp", "iat", "workflow_sha", "repository_id"):
            self.reject(self.signed({k: v for k, v in self.claims.items() if k != field}))
        self.fetch.assert_not_called()

    def test_scope_policies(self):
        for change in [dict(event_name="pull_request"), dict(event_name="pull_request_target"),
                       dict(event_name="workflow_run"), dict(event_name="dynamic"), dict(ref="refs/pull/1/head"),
                       dict(workflow_sha="main"), dict(workflow_ref=WORKFLOW.replace("garden", "other")),
                       dict(job_workflow_ref=WORKFLOW), dict(job_workflow_sha="b"*40),
                       dict(repository_id="*"), dict(repository_owner_id=12345), dict(environment=""),
                       dict(sub="repo:garden/api:pull_request"), dict(unknown="anything")]:
            with self.assertRaises(oidc.Invalid):
                oidc.validate(dict(POLICY, claims=dict(POLICY["claims"], **change)))
        for change in [dict(audience=""), dict(audience="*"), dict(kind="other"), dict(jwks_uri="https://fake")]:
            with self.assertRaises(oidc.Invalid):
                oidc.validate(dict(POLICY, **change))
        self.fetch.assert_not_called()

    def test_reusable_and_environment(self):
        pin = "1"*40
        claims = dict(job_workflow_ref="ops/trusted/.github/workflows/a.yml@" + pin,
                      job_workflow_sha=pin, environment="qa:blue",
                      sub="repo:garden@67890/api@12345:environment:qa%3Ablue")
        policy = dict(POLICY, claims=dict(POLICY["claims"], **claims), audience="https://gateway.example/read")
        for changes in (dict(sub="repo:garden/api:environment:qa%3Ablue"), dict(environment="prod"),
                        dict(job_workflow_sha="2"*40), dict(job_workflow_ref=WORKFLOW)):
            with self.assertRaises(oidc.Invalid):
                oidc.verify(self.signed(aud=policy["audience"], **dict(claims, **changes)), policy, self.db)
        accepted = self.signed(aud=policy["audience"], **claims)
        self.assertEqual(oidc.verify(accepted, policy, self.db), "github:12345:345:1")
        self.assertEqual(oidc.verify(self.signed(job_workflow_ref=WORKFLOW, job_workflow_sha="a"*40),
                                     POLICY, self.db), "github:12345:345:1")

    def test_rotation_unknown_key_and_expiry(self):
        oidc.verify(self.signed(), POLICY, self.db)
        self.fetch.return_value = self.keys[1:]
        token = self.signed(header=dict(HEADER, kid="second"), kid="second", jti="rotated")
        self.assertEqual(oidc.verify(token, POLICY, self.db), "github:12345:345:1")
        self.reject(self.signed(jti="gone"))
        self.reject(self.signed(jti="missing"))
        self.assertEqual(self.fetch.call_count, 3)
        with patch.object(oidc.time, "monotonic", return_value=oidc._expires+1):
            self.fetch.side_effect = TimeoutError("private transport message")
            self.reject(self.signed(header=dict(HEADER, kid="second"), kid="second", jti="expired-cache"))

    def test_bad_header_and_malformed_input(self):
        for changes in [dict(alg="none"), dict(alg="HS256"), dict(alg="PS256"), dict(kid="../key"),
                        dict(typ="other"), dict(jku="https://invalid.example"), dict(crit=["custom"])]:
            self.reject(self.signed(header=dict(HEADER, **changes)))
        duplicate = b'{"sub":"another",' + json.dumps(self.claims).encode()[1:]
        for value in (None, "a.b.c", "a"*32769, self.signed(duplicate), self.signed()+"="):
            self.reject(value)
        self.fetch.assert_not_called()
        self.fetch.return_value = self.keys[:1] * 2
        self.reject(self.signed())
