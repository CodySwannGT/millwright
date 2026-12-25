"""Offline release identity check for independently installed operator tools.

Use a reviewed copy outside the installation under inspection. The caller owns
the stable snapshot, trusted key fingerprint and approved runtime identities.
"""

import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile


def _require(condition):
    if not condition:
        raise ValueError("unverified installed release")


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _unique(items):
    result = dict(items)
    _require(len(result) == len(items))
    return result


def reviewed_runtime(state, files, *, signer, host, channel, family, approved):
    """Check the active signed release and return its independently approved code digest.

    files maps every installed path to [sha256, executable]. The trusted caller
    must measure the entire active directory and recheck its identity and the
    install state after measurement. No release code is loaded or executed.
    """
    try:
        active = state["active"]
        _require(state["healthy"] == active and "switch" not in state)
        _require(re.fullmatch("[0-9a-f]{64}", active))
        key = state["keys"][signer].encode()
        _require(_digest(key) == signer and signer not in state["revoked"])
        receipt = state["attestations"][active]
        _require(len(receipt["manifest"]) <= 32768 and len(receipt["signature"]) <= 512)
        raw = bytes.fromhex(receipt["manifest"])
        signature = bytes.fromhex(receipt["signature"])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / "public").write_bytes(key)
            (path / "manifest").write_bytes(raw)
            (path / "signature").write_bytes(signature)
            subprocess.run(
                ["openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", "public",
                 "-in", "manifest", "-sigfile", "signature"],
                cwd=path, capture_output=True, check=True, timeout=10,
            )
        release = json.loads(raw, object_pairs_hook=_unique)
        _require(_canonical(release) == _canonical(state["versions"][active]))
        _require(release["sha256"] == active and release["signer"] == signer and release["dirty"] is False)
        _require(release["host"] == host and release["channel"] == channel)
        _require(_canonical([release["schema"], release["database"]]) == b"[1,[1,1]]")
        _require(re.fullmatch(re.escape(family) + r"\.(0|[1-9][0-9]*)", release["version"]))
        _require(_digest(_canonical(files)) == release["files"])
        runtime = {k: v for k, v in files.items() if k.startswith(("engine/", "scripts/"))}
        _require(any(k.startswith("engine/") for k in runtime) and any(k.startswith("scripts/") for k in runtime))
        digest = _digest(_canonical(runtime))
        _require(isinstance(approved, (list, tuple, set, frozenset)) and digest in approved)
        return digest
    except (KeyError, AttributeError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ValueError("unverified installed release") from exc
