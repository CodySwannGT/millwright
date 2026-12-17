"""Bitwarden Secrets Manager adapter shared by the local broker and isolated gateway."""

import json
import os
import re
import subprocess
import tempfile

from core import Error, require

UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"


def validate(provider, secret):
    require(set(provider) in ({"kind", "organization", "project"},
                              {"kind", "organization", "project", "server"}), "invalid_provider")
    require(all(isinstance(v, str) and re.fullmatch(UUID, v)
                for v in (secret, provider["organization"], provider["project"])), "invalid_bitwarden_id")


def fetch(token, secret, server=None, *, organization=None, project=None):
    """Use only the official CLI in a clean home. Never forward command output or include token in argv."""
    argv = ["bws", "secret", "get", secret, "--output", "json"]
    if server:
        argv.extend(["--server-url", server])
    try:
        with tempfile.TemporaryDirectory() as home:
            p = subprocess.run(argv, env=dict(PATH=os.environ["PATH"], HOME=home, BWS_ACCESS_TOKEN=token),
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=30, cwd=home)
        require(p.returncode == 0, "VAULT_UNAVAILABLE")
        item = json.loads(p.stdout)
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
        raise Error("VAULT_UNAVAILABLE") from None
    require(isinstance(item, dict) and item.get("id") == secret
            and (organization is None or item.get("organizationId") == organization)
            and (project is None or item.get("projectId") == project), "VAULT_MISMATCH")
    value = item.get("value")
    require(isinstance(value, str) and value and "\n" not in value and "\r" not in value, "MALFORMED_CREDENTIAL")
    return value


def resolve(provider, secret, token):
    return fetch(token, secret, provider.get("server"), organization=provider["organization"], project=provider["project"])
