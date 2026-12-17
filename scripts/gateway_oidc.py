"""Verify one GitHub Actions ID token per gateway request. No token controls a key URL."""

import base64
import http.client
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import time

from factory_common import Invalid, encode, require, run, sha, unique

HOST = "token.actions.githubusercontent.com"
ISSUER = "https://" + HOST
REQUIRED = {"repository", "repository_id", "repository_owner_id", "ref", "event_name", "workflow_ref",
            "workflow_sha", "repository_visibility", "runner_environment"}
REUSABLE = {"job_workflow_ref", "job_workflow_sha"}
ID = r"[1-9][0-9]{0,19}"
REPO = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}"
REF = r"refs/(?:heads|tags)/[^\s:*?\[\\~^]+"
WORKFLOW = r"/\.github/workflows/[^/@*?]+\.ya?ml@"
SHA = r"[a-f0-9]{40}"
DENIED = "github_oidc_denied"
INVALID = "invalid_github_policy"


def _subjects(c):
    # GitHub's default subject includes IDs on new and opted-in repositories.
    owner, repo = c["repository"].split("/")
    immutable = f"{owner}@{c['repository_owner_id']}/{repo}@{c['repository_id']}"
    context = ("environment:" + c["environment"].replace(":", "%3A")
               if "environment" in c else "ref:" + c["ref"])
    return {f"repo:{name}:{context}" for name in (immutable, c["repository"])}


def validate(policy):
    require(isinstance(policy, dict) and set(policy) == {"kind", "audience", "claims"}
            and policy["kind"] == "github" and isinstance(policy["audience"], str)
            and re.fullmatch(r"[!-~]{1,512}", policy["audience"]) and "*" not in policy["audience"], INVALID)
    c = policy["claims"]
    require(isinstance(c, dict) and REQUIRED <= set(c) <= REQUIRED | REUSABLE | {"sub", "environment"}
            and all(isinstance(s, str) and 0 < len(s) <= 1024 and s.isprintable() for s in c.values()), INVALID)
    require(re.fullmatch(REPO, c["repository"]) and c["repository"].split("/")[1] not in (".", "..")
            and all(re.fullmatch(ID, c[k]) for k in ("repository_id", "repository_owner_id"))
            and c["event_name"] in ("push", "workflow_dispatch", "schedule")
            and c["repository_visibility"] in ("public", "private", "internal")
            and c["runner_environment"] in ("github-hosted", "self-hosted")
            and re.fullmatch(REF, c["ref"]) and ".." not in c["ref"]
            and re.fullmatch(re.escape(c["repository"]) + WORKFLOW + re.escape(c["ref"]), c["workflow_ref"])
            and re.fullmatch(SHA, c["workflow_sha"]), INVALID)
    if REUSABLE.intersection(c):
        require(REUSABLE <= set(c) and re.fullmatch(SHA, c["job_workflow_sha"])
                and re.fullmatch(REPO + WORKFLOW + "(?:" + REF + "|" + c["job_workflow_sha"] + ")",
                                 c["job_workflow_ref"]), INVALID)
    require("sub" not in c or c["sub"] in _subjects(c), INVALID)
    return policy


def _decode(value):
    require(isinstance(value, str) and re.fullmatch("[A-Za-z0-9_-]+", value), DENIED)
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    require(base64.urlsafe_b64encode(raw).rstrip(b"=") == value.encode(), DENIED)
    return raw


def _json(raw):
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    require(isinstance(value, dict), DENIED)
    return value


def _fetch():
    # Pinned to the jwks_uri in GitHub's public OpenID configuration. No redirects.
    conn = http.client.HTTPSConnection(HOST, timeout=5)
    try:
        conn.request("GET", "/.well-known/jwks")
        response = conn.getresponse()
        require(response.status == 200, DENIED)
        raw = response.read(131073)
        require(len(raw) <= 131072, DENIED)
        return _json(raw)["keys"]
    finally:
        conn.close()


# The gateway dispatches sequentially. Rate-limit misses as well as failed downloads.
_keys = {}
_expires = _retry = 0


def _key(kid):
    global _keys, _expires, _retry
    now = time.monotonic()
    if now >= _expires or kid not in _keys:
        require(now >= _retry, DENIED)
        _retry = now + 10
        fresh = _fetch()
        require(isinstance(fresh, list) and 0 < len(fresh) <= 64, DENIED)
        keys = {k["kid"]: k for k in fresh}
        require(len(keys) == len(fresh), DENIED)
        _keys, _expires = keys, now + 300
        if kid in keys:
            _retry = 0
    key = _keys[kid]
    require(key["kty"] == "RSA" and key["alg"] == "RS256" and key["use"] == "sig"
            and key.get("key_ops", ["verify"]) == ["verify"] and key["e"] == "AQAB", DENIED)
    modulus = _decode(key["n"])
    require(len(modulus) in (256, 384, 512) and modulus[0] >= 128, DENIED)
    return modulus


def _signature(header, message, signature):
    require(set(header) <= {"typ", "alg", "kid", "x5t"} and header["typ"] == "JWT"
            and header["alg"] == "RS256" and re.fullmatch("[A-Za-z0-9._-]{1,128}", header["kid"]), DENIED)
    modulus = _key(header["kid"])
    require(len(signature) == len(modulus), DENIED)
    # Some GitHub keys have no x5c. OpenSSL constructs an RSA public key from
    # the published n and e, and verifies PKCS#1 v1.5 SHA-256 over the exact JWT bytes.
    with tempfile.TemporaryDirectory() as tmp:
        conf, key, sig = (Path(tmp) / file for file in ("key.cnf", "key.der", "signature"))
        conf.write_text("asn1=SEQUENCE:rsa\n[rsa]\nn=INTEGER:0x" + modulus.hex() + "\ne=INTEGER:65537\n")
        sig.write_bytes(signature)
        run(["openssl", "asn1parse", "-genconf", conf, "-noout", "-out", key], DENIED, timeout=4)
        run(["openssl", "dgst", "-sha256", "-keyform", "DER", "-verify", key, "-signature", sig,
             "-sigopt", "rsa_padding_mode:pkcs1"], DENIED, timeout=4, input=message)


def _identity(t, policy):
    c = policy["claims"]
    require(t["iss"] == ISSUER and t["aud"] == policy["audience"] and t["sub"] in _subjects(c)
            and all(t[k] == v for k, v in c.items())
            and t["repository_owner"] == c["repository"].split("/")[0]
            and ("environment" in t) == ("environment" in c)
            and not t.get("head_ref") and not t.get("base_ref"), DENIED)
    if not REUSABLE.intersection(c) and REUSABLE.intersection(t):
        # Ordinary jobs can also report the caller as their job workflow.
        require(t["job_workflow_ref"] == c["workflow_ref"] and t["job_workflow_sha"] == c["workflow_sha"], DENIED)
    require(re.fullmatch(ID, t["run_id"]) and re.fullmatch(ID, t["run_attempt"])
            and re.fullmatch("[A-Za-z0-9._-]{1,128}", t["jti"]), DENIED)
    require(all(type(t[k]) is int for k in ("nbf", "iat", "exp"))
            and 0 < t["nbf"] <= t["iat"] <= time.time() < t["exp"] <= t["iat"] + 600, DENIED)
    return f"github:{c['repository_id']}:{t['run_id']}:{t['run_attempt']}"


def _consume(db, t):
    # Claim the issuer's nonce durably before any provider operation. Retried
    # requests, including after transport failures, need a new ID token.
    require(not db.in_transaction, DENIED)
    db.execute("BEGIN IMMEDIATE")
    try:
        now = int(time.time())
        require(t["iat"] <= now < t["exp"], DENIED)
        db.execute("CREATE TABLE IF NOT EXISTS oidc_used (nonce TEXT PRIMARY KEY, expires INTEGER NOT NULL)")
        db.execute("DELETE FROM oidc_used WHERE expires <= ?", (now,))
        nonce = sha(encode([ISSUER, t["aud"], t["jti"]]))
        db.execute("INSERT INTO oidc_used VALUES (?,?)", (nonce, t["exp"]))
        db.execute("COMMIT")
    except Exception:
        db.rollback()
        raise


def verify(token, policy, db):
    validate(policy)
    try:
        require(isinstance(token, str) and len(token) <= 32768, DENIED)
        head, payload, sig = token.split(".")
        claims = _json(_decode(payload))
        identity = _identity(claims, policy)
        _signature(_json(_decode(head)), (head + "." + payload).encode(), _decode(sig))
        _consume(db, claims)
        return identity
    except (Invalid, KeyError, ValueError, TypeError, OSError, RecursionError, http.client.HTTPException,
            sqlite3.Error):
        raise Invalid(DENIED) from None
