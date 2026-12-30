"""One authority per trust domain. The hash chain is for integrity checks, not authentication."""

import hashlib
import importlib
import json
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path


class Error(Exception):
    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = self.reason = code
        self.message = message or code


def require(condition, code, message=""):
    if not condition:
        raise Error(code, message)


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(obj):
    return hashlib.sha256(obj if isinstance(obj, bytes) else canonical(obj).encode()).hexdigest()


def read_artifact(home, h):
    require(re.fullmatch("[0-9a-f]{64}", h), "digest")
    path = home / "artifacts" / h
    require(path.is_file(), "missing_artifact")
    b = path.read_bytes()
    require(digest(b) == h, "artifact_corrupt")
    return b


def now():
    # MW_TEST_CLOCK and MW_TEST_SEED make a request reproducible, so the Rust engine can be compared
    # with this one on twin homes (engine-rs/mw-shadow). Never set them on a factory.
    clock = os.environ.get("MW_TEST_CLOCK")
    return int(clock) if clock else int(time.time())


_test_ids = [0]


def uid():
    seed = os.environ.get("MW_TEST_SEED")
    if seed:
        _test_ids[0] += 1
        return hashlib.sha256(f"{seed}/{_test_ids[0]}".encode()).hexdigest()[:32]
    return secrets.token_hex(16)


def safe(s):
    require(
        isinstance(s, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}", s) and ".." not in s,
        "invalid_id",
    )
    return s


ROOT = Path(__file__).resolve().parents[1]


def catalog():
    """List only installed owners without initializing their implementation."""
    from operations import HANDLERS

    return {
        op: (name, description)
        for name, commands in HANDLERS.items()
        if (ROOT / "engine" / f"{name}.py").is_file()
        for op, description in commands.items()
    }


def registry():
    """Load all handlers for callers that explicitly verify the complete runtime."""
    return {op: (importlib.import_module(name), desc) for op, (name, desc) in catalog().items()}


class Context:
    def __init__(self, home, request, init=False, *, snapshot=False):
        self.root, self.home, self.request = ROOT, home, request
        self.poll = None
        self.recheck = 0
        self.actor = self.role = "owner"
        self.instance = ""
        if init:
            home.mkdir(mode=0o700, parents=True, exist_ok=True)
        require(
            home.is_dir() and home.stat().st_uid == os.getuid() and not home.stat().st_mode & 0o077,
            "private_home",
            "Run setup with an owner-only MW_HOME",
        )
        path = home / "state.db"
        require(init or path.exists(), "setup_required")
        self.db = sqlite3.connect(path, timeout=45, isolation_level=None)
        try:
            self._open(init, snapshot)
        except BaseException:
            self.close()
            raise

    def close(self):
        try:
            self.db.close()
        finally:
            if getattr(self, "_writer_lock", None):
                self._writer_lock.close()

    def _open(self, init, snapshot):
        home = self.home
        self.db.row_factory = sqlite3.Row
        version = self.db.execute("pragma user_version").fetchone()[0]
        require(version in (0, 1, 2, 3, 4), "schema")
        if init:
            # Repeated setup must never lower the minimum reader of an existing home.
            if not version:
                self.db.executescript((ROOT / "engine" / "schema.sql").read_text())
            for name in ("repos", "intelligence", "artifacts", "workspaces", "keys", "logs"):
                (home / name).mkdir(exist_ok=True)
        # A pure owner read need not queue behind an unrelated write.
        # Acquire the shared authority before pinning a WAL snapshot, then
        # check retirement again under that lock. Legacy homes still use
        # the normal writer transaction to enroll their authority.
        self.snapshot = snapshot and not init and self.get("writer", "primary") is not None
        if self.snapshot:
            self.db.execute("PRAGMA query_only=ON")
            self.fence()
            self.db.execute("BEGIN")
            require(not self.all("retirement"), "WRITER_FENCED")
            require(self.get("writer", "primary"), "WRITER_AUTHORITY_OFFLINE")
        else:
            self.db.execute("BEGIN IMMEDIATE")
        s = self.get("system", "instance")
        if not s:
            require(init, "setup_required")
            self.instance = uid()
            s = self.put(
                "system", "instance", dict(uuid=self.instance, paused=False, autonomous=False, slots=1)
            )
            self.put("worker", "local", dict(enabled=True, generation=1, slots=1, qualified=False))
            self.put(
                "profile", "offline", dict(provider="offline", model="patch", enabled=True, metered=False)
            )
        self.instance = s["uuid"]
        self.fence()

    def wake_by(self, deadline):
        """Time-sensitive work bounds how long an unchanged idle observation can be reused."""
        self.recheck = min(self.recheck, deadline)

    def fence(self):
        from ops_writer import fence

        fence(self)

    def lock(self):
        if not self.db.in_transaction:
            self.db.execute("BEGIN IMMEDIATE")
            self.fence()

    def unlock(self):
        self.db.commit()

    def commit(self):
        self.unlock()
        self.lock()

    def get(self, kind, id, default=None):
        r = self.db.execute("select data from records where kind=? and id=?", (kind, id)).fetchone()
        return json.loads(r[0]) if r else default

    def need(self, kind, id):
        v = self.get(kind, id)
        require(v is not None, "missing", f"{kind} {id} not found")
        return v

    def all(self, kind):
        return [
            json.loads(r[0])
            for r in self.db.execute("select data from records where kind=? order by rowid", (kind,))
        ]

    def put(self, kind, id, data, expected=None):
        require(self.db.in_transaction, "unlocked")
        rev = self.get(kind, id, {}).get("rev", 0)
        require(expected is None or rev == expected, "stale_revision", f"{kind} {id} at {rev}")
        obj = dict(data, id=id, rev=rev + 1, updated=now())
        self.db.execute("insert or replace into records values(?,?,?)", (kind, id, canonical(obj)))
        self.event(kind, id, obj)
        return obj

    def delete(self, kind, id):
        require(self.db.in_transaction, "unlocked")
        self.db.execute("delete from records where kind=? and id=?", (kind, id))
        self.event(kind, id, {"deleted": True})

    def event(self, kind, id, data):
        require(self.db.in_transaction, "unlocked")
        prev = self.db.execute("select hash from events order by seq desc limit 1").fetchone()
        row = (
            str(kind),
            str(id),
            self.actor,
            now(),
            canonical(dict(schema=1, request=self.request, instance=self.instance, body=data)),
            prev[0] if prev else "",
        )
        self.db.execute(
            "insert into events(kind,id,actor,at,data,prev,hash) values(?,?,?,?,?,?,?)", (*row, digest(row))
        )

    def blob(self, data):
        h = digest(data)
        path = self.home / "artifacts" / h
        if not path.exists():
            from ops_writer import write

            write(path, data)
        self.read(h)
        return h

    def read(self, h):
        return read_artifact(self.home, h)

    def call(self, op, a):
        if op == "platform.notes":
            return json.loads((self.root / "docs/changelog.json").read_text())
        if op == "setup":
            s = self.need("system", "instance")
            if a:
                require(
                    set(a) <= set(("label", "slots", "mode", "routing", "expected"))
                    and type(a.get("slots", 1)) == int
                    and 1 <= a.get("slots", 1) <= 128,
                    "invalid_setup",
                )
                import worker_policy
                worker_policy.validate(a)
                if "label" in a:
                    safe(a["label"])
                config = {k: v for k, v in a.items() if k != "expected"}
                if s.get("initial") == config:
                    return s
                require(
                    "initial" not in s and not self.all("attempt") and s["rev"] == 1, "already_configured"
                )
                if "mode" in a:
                    self.call("cost.policy", {"id": "factory", "mode": a["mode"]})
                w = self.need("worker", "local")
                self.put("worker", "local", dict(w, slots=a.get("slots", 1), qualified=False))
                s = self.put("system", "instance", dict(s, **config, initial=config), a.get("expected", 1))
            return s
        if op == "audit.verify":
            prev = ""
            n = 0
            for r in self.db.execute("select * from events order by seq"):
                require(prev == r["prev"] and digest(r[1:-1]) == r["hash"], "audit_corrupt")
                prev = r["hash"]
                n += 1
            return dict(count=n, head=prev)
        if op == "record":
            return self.need(a["kind"], a["id"])
        if op == "list":
            if a["kind"] == "project" and a.get("workloads") is True:
                import readiness
                return readiness.workloads(self)
            return self.all(a["kind"])
        if op == "evidence":
            return dict(hash=a["hash"], text=self.read(a["hash"]).decode(errors="replace")[:100000])
        reg = catalog()
        require(op in reg, "unknown_operation", "Try millwright --help")
        handler = importlib.import_module(reg[op][0])
        return handler.handle(self, op, a)
