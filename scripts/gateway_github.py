"""Mint a repository-scoped GitHub App token for a pinned controller identity."""

import base64
from datetime import datetime
import http.client
import json
from pathlib import Path
import re
import signal
import tempfile
import time

from factory_common import Invalid, encode, require, run, unique, valid

BAD = "invalid_github_app"
DENIED = "github_app_denied"
MAXIMUM = dict(contents="write", issues="write", pull_requests="write", checks="read",
               statuses="read", actions="read", workflows="write")
IDS = {"app_id", "installation_id", "repository_id"}


def _subset(requested, maximum):
    # An omitted permissions object would grant every permission of the installation.
    return isinstance(requested, dict) and bool(requested) and all(
        k in maximum and v in ("read", maximum[k]) for k, v in requested.items())


def _sends(permissions):
    """The right to change pipeline files is only for a connection that sends changes out anyway."""
    return "workflows" not in permissions or permissions.get("contents") == permissions.get("pull_requests") == "write"


def installation_allows(installation, operations):
    return (_subset(installation, MAXIMUM) and _subset(operations, installation)
            and _sends(installation) and _sends(operations))


def validate(github):
    keys = IDS | {"repository", "permissions"}
    require(isinstance(github, dict) and keys <= set(github) <= keys | {"installation_permissions"}
            and all(type(github[k]) is int and 0 < github[k] < 2**63 for k in IDS)
            and valid(r"[A-Za-z0-9](?:[A-Za-z0-9_-]{0,37}[A-Za-z0-9])?/[a-zA-Z0-9_.-]{1,100}", github["repository"])
            and not github["repository"].lower().endswith((".", ".git"))
            and installation_allows(github.get("installation_permissions", github["permissions"]),
                                    github["permissions"]), BAD)


def allowed(request, op, actor):
    return (isinstance(actor, str) and re.fullmatch(r"mtls:[a-f0-9]{64}", actor)
            and set(request) == {"op", "operation", "instance", "project", "github", "permissions"}
            and request["op"] == "github-token"
            and all(request[k] == op["scope"][k] for k in ("operation", "instance", "project"))
            and encode(request["github"]) == encode(op["github"])
            and _subset(request["permissions"], op["github"]["permissions"]))


def _pack(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def _jwt(app_id, secret):
    require(0 < len(secret) <= 16384, DENIED)
    key = base64.b64decode(secret, validate=True)
    now = int(time.time())
    claims = dict(iat=now - 60, exp=now + 300, iss=str(app_id))
    message = _pack(encode(dict(alg="RS256", typ="JWT"))) + b"." + _pack(encode(claims))
    # Only public claims touch disk. Feed the protected key to OpenSSL through stdin.
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "claims"
        source.write_bytes(message)
        sig = run(["openssl", "dgst", "-sha256", "-sign", "/dev/stdin", "-passin", "pass:",
                   "-sigopt", "rsa_padding_mode:pkcs1", source], DENIED, timeout=5, input=key)
    require(len(sig) >= 256, DENIED)
    return (message + b"." + _pack(sig)).decode("ascii")


def _api(path, jwt, body=None):
    headers = {"User-Agent": "Millwright-Gateway", "X-GitHub-Api-Version": "2026-03-10",
               "Authorization": "Bearer " + jwt, "Accept": "application/vnd.github+json",
               "Content-Type": "application/json"}
    client = http.client.HTTPSConnection("api.github.com", timeout=6)
    try:
        client.request("GET" if body is None else "POST", path, headers=headers,
                       body=None if body is None else encode(body))
        with client.getresponse() as response:
            require(response.status == (200 if body is None else 201), DENIED)
            raw = response.read(262145)
            require(len(raw) <= 262144, DENIED)
            value = json.loads(raw, object_pairs_hook=unique)
            require(isinstance(value, dict), DENIED)
            return value
    finally:
        client.close()


def _check(value, expected):
    # GitHub can include automatic read-only metadata access in either response.
    require(value["repository_selection"] == "selected" and
            value["permissions"] in (expected, dict(expected, metadata="read")), DENIED)


class PolicyExpiring(Invalid):
    """The current policy cannot cover another full token lifetime."""


def require_window(expires):
    if not time.time() + 3600 < expires:
        raise PolicyExpiring(DENIED)


def issue(github, permissions, secret, expires):
    validate(github)
    require(_subset(permissions, github["permissions"]), DENIED)
    require_window(expires)
    jwt = _jwt(github["app_id"], secret)
    name = github["repository"]
    owner = name.split("/")[0]
    try:
        signal.alarm(18)
        installation = _api(f"/repos/{name}/installation", jwt)
        _check(installation, github.get("installation_permissions", github["permissions"]))
        account = installation["account"]
        require(type(installation["id"]) is int and installation["id"] == github["installation_id"]
                and type(installation["app_id"]) is int and installation["app_id"] == github["app_id"]
                and installation["suspended_at"] is None and installation.get("suspended_by") is None
                and account["login"] == owner and type(account["id"]) is int and account["id"] > 0
                and not account.get("suspended_at"), DENIED)
        data = _api(f"/app/installations/{github['installation_id']}/access_tokens", jwt,
                    dict(repository_ids=[github["repository_id"]], permissions=permissions))
    finally:
        signal.alarm(0)
    _check(data, permissions)
    require(isinstance(data["repositories"], list) and len(data["repositories"]) == 1, DENIED)
    repo = data["repositories"][0]
    require(type(repo["id"]) is int and repo["id"] == github["repository_id"] and repo["full_name"] == name
            and repo["owner"]["login"] == owner and type(repo["owner"]["id"]) is int
            and repo["owner"]["id"] == account["id"] and not repo.get("archived") and not repo.get("disabled"),
            DENIED)
    require(isinstance(data["expires_at"], str), DENIED)
    stamp = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
    require(stamp.tzinfo is not None, DENIED)
    end, now = int(stamp.timestamp()), time.time()
    require(now + 60 < end <= min(expires, now + 3660)
            and isinstance(data["token"], str) and re.fullmatch(r"[!-~]{1,8192}", data["token"])
            and data["token"] not in (secret, jwt), DENIED)
    return dict(token=data["token"], expires=end)
