"""Migration control plane. Bound either to a local registry or to a conditional HTTP authority."""

import contextlib
import fcntl
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

from core import Error, canonical, digest, require
from ops import NoRedirect, secret, write

FIELDS = {"writer", "generation", "checks", "schedules", "callbacks", "leases", "routes", "pending_releases"}


def supported(state):
    return (
        isinstance(state, dict)
        and FIELDS <= state.keys() <= FIELDS | {"plan"}
        and type(state["generation"]) is int and state["generation"] > 0
        and state["writer"] in ("lisa", "millwright", "none")
        and all(isinstance(state[k], list) for k in FIELDS - {"writer", "generation"})
        and all(all(isinstance(v, str) and v for v in state[k]) and len(set(state[k])) == len(state[k])
                for k in ("checks", "schedules"))
    )


def initial(state):
    return (supported(state) and state["writer"] == "lisa"
            and not any("millwright" in state[k] for k in ("checks", "schedules")))


def swap(state, plan, owner):
    """Replace only owned entries, preserving order, gaps and all unrelated controls."""
    old = state["writer"]
    require(old in ("lisa", "millwright") and owner in ("lisa", "millwright"), "INVALID_WRITER")
    other = "lisa" if old == "millwright" else "millwright"
    require(not any(other in state[k] for k in ("checks", "schedules")), "CONTROL_COLLISION")
    base = dict(state, plan=plan, generation=state["generation"] + 1, writer="none")
    base["checks"] = [x for value in state["checks"] for x in ([old, other] if value == old else [value])]
    base["schedules"] = [value for value in state["schedules"] if value != old]
    goal = dict(state, plan=plan, generation=state["generation"] + 2, writer=owner)
    for key in ("checks", "schedules"):
        goal[key] = [owner if v == old else v for v in state[key]]
    return base, goal


class Authority:
    def __init__(self, c, spec):
        self.c = c
        self.spec = spec
        self.local = not isinstance(spec, dict)
        if self.local:
            self.path = Path(spec)
        else:
            require(set(spec) == {"ref", "project", "endpoint"}, "INVALID_AUTHORITY")
            grant = c.need("grant", spec["ref"])
            require(grant.get("url") and digest(grant["url"]) == spec["endpoint"], "ENDPOINT_DRIFT")
            self.url = grant["url"]
            self.etag = None

    @contextlib.contextmanager
    def lock(self):
        if not self.local:
            yield
            return
        # The file is atomically replaced. Lock its stable parent, not a retired inode.
        fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def request(self, method, data=None):
        token = secret(self.c, self.spec["ref"], "migration.control", self.spec["project"])
        req = urllib.request.Request(self.url, method=method, headers={"Authorization":"Bearer " + token,
                                     "Cache-Control":"no-cache", "Accept":"application/json"})
        if method == "PUT":
            require(self.etag, "FENCE_UNAVAILABLE")
            req.add_header("If-Match", self.etag)
            req.add_header("Content-Type", "application/json")
            req.add_header("Idempotency-Key", digest(data))
            req.data = canonical(data).encode()
        try:
            with urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({})).open(req,timeout=12) as r:
                if method == "GET":
                    self.etag = r.headers.get("ETag")
                    require(self.etag and self.etag.startswith('"') and self.etag.endswith('"')
                            and r.headers.get("Millwright-Fence") == "generation", "FENCE_UNAVAILABLE")
                    return json.loads(r.read(1024**2))
        except urllib.error.HTTPError as e:
            raise Error("WRITER_DRIFT" if e.code in (409,412) else "AUTHORITY_UNAVAILABLE") from None
        except (OSError, ValueError):
            raise Error("AUTHORITY_UNAVAILABLE") from None

    def read(self):
        if not self.local:
            return self.request("GET")
        try:
            s = self.path.lstat()
            if (self.path.is_file() and not self.path.is_symlink() and s.st_nlink == 1 and s.st_size < 1024**2):
                return json.loads(self.path.read_bytes())
        except (OSError, ValueError):
            pass
        return {}

    def change(self, expected, target):
        require(supported(expected) and supported(target) and self.read() == expected, "WRITER_DRIFT")
        if self.local:
            write(self.path, canonical(target))
        else:
            self.request("PUT", target)
        require(self.read() == target, "READBACK_FAILED")
