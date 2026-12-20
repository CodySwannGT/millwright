"""CI-side issuer. Restrict a runner App token to Actions read on one repository."""

import base64
from datetime import datetime
import os
from pathlib import Path
import stat
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from factory_common import encode, private, read, require, valid
from gateway_github import _api, _check, _jwt

READ = {"actions": "read"}


def protected(path):
    private(path.parent)
    require(
        path.is_absolute()
        and path.resolve() == path
        and stat.S_ISREG(path.lstat().st_mode)
        and path.stat().st_uid == os.getuid()
        and not path.stat().st_mode & 0o077
        and path.stat().st_size <= 16384,
        "private_ci_file_required",
    )


def issue(config, secret, api=_api):
    """Never grant the administration permission that runner registration needs."""
    require(
        set(config) == {"app_id", "repository", "repository_id", "installation_id", "private_key"}
        and valid(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}", config["repository"])
        and not config["repository"].lower().endswith((".", ".git"))
        and all(
            type(config[k]) is int and 0 < config[k] < 2**63
            for k in ("app_id", "installation_id", "repository_id")
        ),
        "ci_signing_scope",
    )
    name, rid = config["repository"], config["repository_id"]
    jwt = _jwt(config["app_id"], base64.b64encode(secret))
    install = api(f"/repos/{name}/installation", jwt)
    require(
        type(install["id"]) is int
        and install["id"] == config["installation_id"]
        and type(install["app_id"]) is int
        and install["app_id"] == config["app_id"]
        and install["suspended_at"] is None
        and not install.get("suspended_by")
        and install["account"]["login"] == name.split("/")[0]
        and type(install["account"]["id"]) is int
        and install["account"]["id"] > 0
        and not install["account"].get("suspended_at"),
        "ci_installation_changed",
    )
    _check(install, dict(READ, administration="write"))
    data = api(
        f"/app/installations/{install['id']}/access_tokens", jwt, dict(repository_ids=[rid], permissions=READ)
    )
    _check(data, READ)
    (repo,) = data["repositories"]
    require(
        type(repo["id"]) is int
        and repo["id"] == rid
        and repo["full_name"] == name
        and repo["owner"]["login"] == install["account"]["login"]
        and type(repo["owner"]["id"]) is int
        and repo["owner"]["id"] == install["account"]["id"]
        and not repo.get("disabled")
        and not repo.get("archived"),
        "ci_repository_changed",
    )
    stamp = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
    require(
        stamp.tzinfo
        and time.time() + 60 < stamp.timestamp() <= time.time() + 3660
        and data["token"] != jwt
        and valid(r"[!-~]{1,8192}", data["token"]),
        "ci_token_invalid",
    )
    return dict(
        repository=name,
        repository_id=rid,
        token=data["token"],
        expires=int(stamp.timestamp()),
        permissions=READ,
    )


def main():
    try:
        require(len(sys.argv) == 2 and stat.S_ISFIFO(os.fstat(1).st_mode), "ci_private_pipe_required")
        path = Path(sys.argv[1])
        protected(path)
        config = read(path)
        key = Path(config["private_key"])
        protected(key)
        sys.stdout.buffer.write(encode(issue(config, key.read_bytes())))
        return 0
    except Exception:
        print("Unable to issue the CI observer grant. Check the private scope and pipe.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
