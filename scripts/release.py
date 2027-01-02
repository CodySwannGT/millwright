#!/usr/bin/env python3
"""Offline-capable package signer and independent atomic installer/reconciler."""

import argparse
import fcntl
import gzip
import hashlib
import http.client
import io
import json
import os
import platform
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from contextlib import closing
from pathlib import Path
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
HOST = platform.system() + "-" + platform.machine()
CHANNELS = ["stable", "canary", "early", "conservative"]
MAX = 256 * 1024**2
TRIES = 3  # Full checks of one version in a row, and only after one that was cut off.
PATIENCE = 150  # Seconds after which no further full check begins, so an answer comes within the caller's limit.
SAVING = 5  # Seconds to wait while a new version saves an answer.
CUT_OFF = ("executor_unavailable", "service_unavailable", "budget_exhausted")
# The three practice checks of `commission`, and the answer each must get.
PRACTICE = (("invalid syntax", "failed", "static_failure"), ("a failing test", "failed", None),
            ("a passing test", "passed", None))
# Why a version is not installed, and what to do about it. An agent can rely on these names.
CAUSES = {
    "feed_unreachable": "Check the feed's address, and that this machine can reach it. Then run the update again.",
    "feed_invalid": "Publish the release again. What the feed offers is damaged or incomplete.",
    "untrusted_signer": "Find out who signed the release. Trust a new key only after confirming it independently.",
    "bad_signature": "Do not install this release. Find out who changed it, then publish it again.",
    "expired_release": "Publish a newer release. This one is past its date.",
    "wrong_platform": "Use the feed for this machine and channel.",
    "older_release": "Check that the feed is current. To go back on purpose, use platform rollback.",
    "practice_check_failed": "Keep the running version. The new one gave a wrong answer. Report it and use the next release.",
    "practice_check_cut_off": "Check the load of this machine and that Docker answers. Then run the update again.",
    "practice_check_unclear": "Check the load of this machine and that Docker answers. Then run the update again.",
    "version_failed": "Keep the running version. The new one does not work here. Report it and use the next release.",
    "installation": "Read platform status and the installer's own message, then repair this installation.",
    "unexpected": "Read the installer's own message where it runs, for example with recovery.py install.",
}


class Held(RuntimeError):
    """The running version stays. The detail must not repeat a path, an address or a program's output."""

    def __init__(self, cause, detail):
        super().__init__(detail)
        self.cause = cause


def require(test, reason, cause="installation"):
    if not test:
        raise Held(cause, reason)


def explain(error):
    """Return the cause, a detail that is safe to pass on and the next step."""
    known = isinstance(error, Held)
    cause = error.cause if known else "unexpected"
    return dict(cause=cause, detail=str(error) if known else type(error).__name__, next=CAUSES[cause])


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def run(*args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, timeout=60, **kwargs).stdout.strip().decode()


def inventory(root):
    # Check content AND execute bits after unpack and before every switch.
    rows = {}
    for p in sorted(root.rglob("*")):
        if p.is_symlink():
            raise RuntimeError("link in release")
        if p.is_file():
            rows[str(p.relative_to(root))] = [sha(p.read_bytes()), bool(p.stat().st_mode & 0o111)]
    return sha(encode(rows))


def inputs():
    yield ROOT / "target/release/millwright", "bin/millwright"
    for name in (
        "engine",
        "scripts",
        "skills",
        "docs",
        "examples",
        "tests",
        "node_modules/@babel",
        "node_modules/playwright",
        "node_modules/playwright-core",
    ):
        for p in sorted((ROOT / name).rglob("*")):
            if p.is_relative_to(ROOT / "scripts/aws/node_modules"):
                continue
            if p.is_file() and not any(
                x.startswith(".") or x == "__pycache__" for x in p.relative_to(ROOT).parts
            ):
                require(not p.is_symlink(), "package symlink")
                yield p, str(p.relative_to(ROOT))
    for name in (
        "package-lock.json",
        "package.json",
        "README.md",
        "Cargo.lock",
        "AGENTS.md",
        "CLAUDE.md",
        "LICENSE",
        "THIRD_PARTY.md",
    ):
        if (ROOT / name).is_file():
            yield ROOT / name, name


def build(a):
    # Project creation and local checkout integration share this runtime input.
    skill = ROOT / "skills/millwright/SKILL.md"
    require(skill.is_file() and skill.stat().st_size, "missing embedded project skill")
    key = Path(a.key).resolve()
    d = Path(a.out).resolve()
    d.mkdir(parents=True, exist_ok=True)
    if not key.exists():
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_bytes(subprocess.check_output(["openssl", "genpkey", "-algorithm", "ED25519"]))
    require(key.stat().st_mode & 0o077 == 0, "protect signing key with mode 600")
    pub = run("openssl", "pkey", "-in", key, "-pubout") + "\n"
    atomic(d / "trust.pem", pub.encode())
    files = {}
    with tempfile.TemporaryDirectory(dir=d) as tmp:
        tar = Path(tmp) / "bundle"
        with (
            tar.open("wb") as f,
            gzip.GzipFile(fileobj=f, mode="wb", filename="", mtime=0, compresslevel=9) as z,
            tarfile.open(fileobj=z, mode="w|") as tf,
        ):
            for p, name in inputs():
                data = p.read_bytes()
                exec_bit = bool(p.stat().st_mode & 0o111)
                entry = tarfile.TarInfo(name)
                entry.mode = 0o755 if exec_bit else 0o644
                entry.size = len(data)
                tf.addfile(entry, io.BytesIO(data))
                files[name] = [sha(data), exec_bit]
        digest = sha(tar.read_bytes())
        os.replace(tar, d / (digest + ".tar.gz"))
        seq = a.sequence or time.time_ns()
        m = dict(
            schema=1,
            channel=a.channel,
            sequence=seq,
            host=HOST,
            database=[1, 1],
            expires=int(time.time()) + a.lifetime,
            version=run(ROOT / "target/release/millwright", "--version"),
            revision=run("git", "rev-parse", "HEAD", cwd=ROOT),
            dirty=bool(run("git", "status", "--porcelain", cwd=ROOT)),
            sha256=digest,
            files=sha(encode(files)),
            signer=sha(pub.encode()),
        )
        meta = d / (a.channel + ".json")
        atomic(meta, encode(m))
        run(
            "openssl",
            "pkeyutl",
            "-sign",
            "-rawin",
            "-inkey",
            key,
            "-in",
            meta,
            "-out",
            d / (a.channel + ".sig"),
        )
    return m


class Strict(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise Held("feed_invalid", "redirect denied")


def get(feed, name, limit):
    try:
        if "://" in feed:
            require(feed.startswith("https://"), "HTTPS required", "feed_invalid")
            with urllib.request.build_opener(Strict).open(feed.rstrip("/") + "/" + name, timeout=15) as r:
                data = r.read(limit + 1)
        else:
            with (Path(feed) / name).open("rb") as f:
                data = f.read(limit + 1)
    except (OSError, http.client.HTTPException) as e:
        why = f"{type(e).__name__} {getattr(e, 'code', '')}".strip()
        raise Held("feed_unreachable", f"{name} could not be read: {why}") from e
    require(len(data) <= limit, "oversized feed object", "feed_invalid")
    return data


def extract(data, root):
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        total = 0
        for e in tf:
            dest = root / e.name
            total += e.size
            require(
                total <= MAX
                and e.isfile()
                and dest.resolve().is_relative_to(root)
                and ".." not in Path(e.name).parts
                and not Path(e.name).is_absolute(),
                "unsafe tar entry",
                "feed_invalid",
            )
            dest.parent.mkdir(exist_ok=True, parents=True)
            with dest.open("xb") as f:
                shutil.copyfileobj(tf.extractfile(e), f)
            dest.chmod(0o555 if e.mode & 0o111 else 0o444)


def word(value):
    """A code from the new version, never its free text."""
    return value if isinstance(value, str) and re.fullmatch("[A-Za-z_]{1,60}", value) else "unknown"


def compare(rows):
    """Return which practice answers are wrong and which never came."""
    wrong, missing = [], []
    for (name, state, reason), (got, why) in zip(PRACTICE, rows, strict=False):
        if (got, why) != (state, reason):
            text = f"{name}: expected {reason or state}, got {word(got)}" + (f" ({word(why)})" if why else "")
            (missing if got == "unavailable" and why in CUT_OFF else wrong).append(text)
    return wrong, missing


def stored(home):
    """Return the practice answers that a new version has saved, in order. Nothing if they cannot be read for certain."""
    try:
        with closing(sqlite3.connect((home / "state.db").as_uri() + "?mode=rw", uri=True, timeout=SAVING,
                                     isolation_level=None)) as db:
            # An answer is decided and saved under this lock. Without it, one could be on its way and missing here.
            db.execute("BEGIN IMMEDIATE")
            rows = {}
            for (data,) in db.execute("SELECT data FROM events WHERE kind='proof' ORDER BY seq"):
                row = json.loads(data)["body"]
                rows[row["id"]] = (row["state"], row.get("reason"))
            return list(rows.values())
    except (sqlite3.Error, AttributeError, KeyError, TypeError, ValueError):
        return []


def unanswered(home, detail, *, ended):
    """Hold the new version after a full check without a result. Any wrong answer it saved before still counts.

    A program that ended by itself has exactly three answers saved, or one may be lost. One that reached the time limit
    can still be at its last check. That one has no answer yet.
    """
    rows = stored(home)
    answers = rows[:-1] if rows and rows[-1][0] == "running" else rows
    wrong, _ = compare(answers)
    if wrong:
        raise Held("practice_check_failed", "; ".join(wrong))
    if not 0 < len(rows) <= len(PRACTICE) or ended and len(answers) < len(PRACTICE):
        raise Held("practice_check_unclear", detail + ", and what they had answered is not certain")
    raise Held("practice_check_cut_off", detail)


def practice(answer, home):
    """Hold the new version after a failed `commission`. An answer that never came is not a wrong one."""
    if answer.get("reason") == "operation_failed" and answer.get("message") == "TimeoutExpired":
        unanswered(home, "the practice checks were cut off", ended=True)
    if answer.get("reason") != "qualification_failed":
        raise Held("practice_check_failed", "the practice checks ended with " + word(answer.get("reason")))
    try:
        rows = [(row["state"], row["reason"]) for row in json.loads(answer["message"])]
    except (KeyError, TypeError, ValueError):
        rows = []
    if len(rows) != len(PRACTICE):
        raise Held("practice_check_failed", "the practice checks gave no readable answer")
    wrong, missing = compare(rows)
    if missing and not wrong:
        raise Held("practice_check_cut_off", "; ".join(missing))
    raise Held("practice_check_failed", "; ".join(wrong) or "the answers were right, their saved proof or review was not")


def qualify(root, m, prefix, window):
    """Check a new version in full beside the running one. Repeat only a check that was cut off, from its start."""
    started = monotonic()
    for tries in range(1, TRIES + 1):
        try:
            return dict(probe(root, m, commission=True), tries=tries)
        except Held as e:
            if e.cause != "practice_check_cut_off":
                raise
            if tries == TRIES or monotonic() - started > PATIENCE:
                raise Held(e.cause, f"{e} (full checks: {tries})") from e
            print("full check cut off, trying again:", e, file=sys.stderr, flush=True)
        check_window(prefix, window)


def probe(root, m, *, commission=False):
    exe = root / "bin/millwright"
    require(inventory(root) == m["files"], "effective tree drift")
    # A check that was cut off can leave a process that still writes there.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        env = dict(
            PATH=os.environ["PATH"],
            MW_HOME=str(Path(tmp) / "instance"),
            HOME=tmp,
            PYTHONDONTWRITEBYTECODE="1",
        )
        try:
            version = run(exe, "--version", env=env, cwd=tmp)
        except (OSError, subprocess.SubprocessError) as e:
            raise Held("version_failed", "the program does not start") from e
        require(version == m["version"], "version mismatch", "version_failed")

        def invoke(op, **params):
            full = op == "commission"
            with subprocess.Popen([exe, op, json.dumps(params)], env=env, cwd=tmp,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as candidate:
                try:
                    output = candidate.communicate(timeout=120)[0]
                except subprocess.TimeoutExpired as e:
                    detail = op + " gave no answer in 120 seconds"
                    if full:
                        # Before it is stopped. An answer that it is just saving would be lost otherwise.
                        unanswered(Path(env["MW_HOME"]), "the practice checks gave no result in 120 seconds", ended=False)
                    raise Held("version_failed", detail) from e
                finally:
                    candidate.kill()
            try:
                answer = json.loads(output)
                good = answer["ok"]
            except (KeyError, TypeError, ValueError) as e:
                raise Held("version_failed", op + " gave no readable answer") from e
            if full and not good:
                practice(answer, Path(env["MW_HOME"]))
            require(good, "candidate failed " + op + " " + word(answer.get("reason")), "version_failed")
            return answer["result"]

        instance = invoke("setup")["uuid"]
        require(invoke("status")["instance"]["uuid"] == instance, "inconsistent instance after restart", "version_failed")
        # Vary held-out inputs and check missing proof and recovery across processes.
        job = "probe-" + os.urandom(12).hex()
        due = int(time.time()) - 2
        invoke("schedule.record", id=job, stage="expected", due=due)
        invoke("schedule.record", id=job, stage="started")
        alert = ["missed_or_failed", job]
        require(alert in invoke("health")["alerts"], "missing completion not detected", "version_failed")
        invoke("schedule.record", id=job, stage="empty")
        require(alert not in invoke("health")["alerts"], "completion not recognized", "version_failed")
        require(invoke("tick")["state"] == "idle", "scheduler not usable", "version_failed")
        report = {"restart": True, "scheduler": True}
        if commission:
            try:
                endpoint = os.getenv("DOCKER_HOST") or run("docker", "context", "inspect", "--format",
                                                           "{{.Endpoints.docker.Host}}")
            except (OSError, subprocess.SubprocessError) as e:
                raise Held("practice_check_cut_off", "Docker did not say where it runs") from e
            require(endpoint.startswith("unix:///"), "qualification requires a local Docker socket")
            env["DOCKER_HOST"] = endpoint
            browsers = Path.home() / ("Library/Caches/ms-playwright" if sys.platform == "darwin" else ".cache/ms-playwright")
            env["PLAYWRIGHT_BROWSERS_PATH"] = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", str(browsers))
            worker = invoke("commission")
            require(worker.get("qualified") and len(worker.get("proofs", [])) >= 3,
                    "commissioning failed", "practice_check_failed")
            report["commission"] = worker["fingerprint"]
            report["proofs"] = [proof["state"] for proof in worker["proofs"]]
        report["audit"] = invoke("audit.verify")["head"]
        return report


def switch(prefix, d):
    link = prefix / "next"
    link.unlink(missing_ok=True)
    link.symlink_to(Path("versions") / d)
    os.replace(link, prefix / "current")


# millwright-update-windows-v1
class WindowClosed(Exception):
    """Qualification finished too late for the updater's reserved time."""


def check_window(prefix, window):
    if window is None:
        return
    # The updater holds the shared locks. Inherit them through qualification so a
    # priority job cannot overlap a surviving installer if the updater is lost.
    folder = prefix / "priority"
    policy = json.loads((folder / "windows.json").read_bytes())
    expected = sha(json.dumps([policy["previous"], policy["jobs"]], sort_keys=True).encode())
    require(expected == policy["revision"] == window["revision"] and policy["jobs"], "window changed")
    for job, (fd, receipt) in zip(policy["jobs"], window["locks"], strict=True):
        path = folder / job["name"]
        require(path.resolve(strict=True) == path and os.path.samestat(os.fstat(fd), path.lstat())
                and not any(name.startswith("pending-") for name in os.listdir(fd))
                and sha((path / "last.json").read_bytes()) == receipt,
                "priority job journal changed")
    choice = prefix / "updates.json"
    if choice.exists() and not json.loads(choice.read_bytes()).get("enabled", True):
        raise WindowClosed
    if not window["since"] <= time.time() < window["before"]:
        raise WindowClosed


def reconcile(a, prefix):
    path = prefix / "install.json"
    new = not path.exists()
    state = (
        {"keys": {}, "revoked": [], "versions": {}, "sequence": 0} if new else json.loads(path.read_bytes())
    )

    def save():
        atomic(path, encode(state))

    if a.action == "status":
        return state
    # The version string is not an identity. If a process died between
    # symlink replacement and receipt commit, recover offline by digest.
    pending = state.get("switch")
    if pending or a.action == "recover":
        reverse = pending and pending["rollback"]
        stable = pending["target"] if reverse else state.get("healthy")
        if stable:
            trusted = state["versions"][stable]
            require(trusted["signer"] not in state["revoked"], "recovery signer revoked")
            require(inventory(prefix / "versions" / stable) == trusted["files"], "recovery tree drift")
            if (prefix / "current").resolve() != prefix / "versions" / stable:
                switch(prefix, stable)
            if reverse:
                state.update(previous=state["active"], active=stable, healthy=stable, pinned=True)
        elif pending:
            (prefix / "current").unlink(missing_ok=True)
        if pending:
            state["interrupted"] = state.pop("switch")
            save()
        if a.action == "recover":
            return state
    if a.action == "rollback":
        if a.failed:
            require(a.failed == state["active"] and not state.get("pinned")
                    and (prefix / "current").resolve() == prefix / "versions" / a.failed,
                    "stale health report")
        prev = state.get("previous")
        require(prev and prev != state["active"], "no previous healthy release")
        m = state["versions"][prev]
        require(m["signer"] not in state["revoked"], "previous signer revoked")
        probe(prefix / "versions" / prev, m)
        if a.failed:
            state["failure"] = dict(release=a.failed, when=int(time.time()))
        state["switch"] = dict(target=prev, rollback=True)
        save()
        switch(prefix, prev)
        del state["switch"]
        state.update(previous=state["active"], active=prev, healthy=prev, pinned=True)
        save()
        return state
    if a.action == "revoke":
        require(a.fingerprint in state["keys"], "unknown signer")
        state["revoked"].append(a.fingerprint)
        save()
        return state
    if a.trust:
        pub = Path(a.trust).read_bytes()
        state["keys"][sha(pub)] = pub.decode()
    require(state["keys"], "pin public key first")
    if a.action == "trust":
        save()
        return state
    if a.action == "watch" and state.get("pinned"):
        return state
    require(a.feed, "specify --feed")
    meta = get(a.feed, a.channel + ".json", 16384)
    signature = get(a.feed, a.channel + ".sig", 256)
    try:
        m = json.loads(meta)
        kid = m["signer"]
    except (KeyError, TypeError, ValueError) as e:
        raise Held("feed_invalid", a.channel + ".json does not describe a release") from e
    require(kid in state["keys"] and kid not in state["revoked"], "untrusted signer", "untrusted_signer")
    with tempfile.TemporaryDirectory(dir=prefix) as temp:
        p = Path(temp)
        (p / "pub").write_text(state["keys"][kid])
        (p / "meta").write_bytes(meta)
        (p / "sig").write_bytes(signature)
        try:
            run(
                "openssl",
                "pkeyutl",
                "-verify",
                "-rawin",
                "-pubin",
                "-inkey",
                p / "pub",
                "-in",
                p / "meta",
                "-sigfile",
                p / "sig",
            )
        except subprocess.CalledProcessError as e:
            raise Held("bad_signature", f"{a.channel}.sig does not belong to {a.channel}.json") from e
        require(m["expires"] > time.time(), "the release is past its date", "expired_release")
        require(
            m["channel"] == a.channel
            and m["host"] == HOST
            and m["schema"] == 1
            and m["database"] == [1, 1],
            "the release is for another machine, channel or database",
            "wrong_platform",
        )
        d = m["sha256"]
        require(len(d) == 64 and bytes.fromhex(d).hex() == d, "bad digest", "feed_invalid")
        require(
            m["sequence"] > state["sequence"]
            or (m["sequence"] == state["sequence"] and state.get("desired") == d),
            "rollback attempt",
            "older_release",
        )
        state.update(sequence=m["sequence"], desired=d, channel=a.channel)
        save()
        root = prefix / "versions" / d
        root.parent.mkdir(exist_ok=True)
        if not root.exists() or inventory(root) != m["files"]:
            data = get(a.feed, d + ".tar.gz", MAX)
            require(sha(data) == d, "archive integrity failure", "feed_invalid")
            extract(data, p / "stage")
            require(inventory(p / "stage") == m["files"], "file integrity failure", "feed_invalid")
            if root.exists():
                root.rename(prefix / ("quarantine-" + str(time.time_ns())))
            (p / "stage").rename(root)
        state.update(installed=d)
        save()
        if a.stage_only:
            return state
        if a.action == "watch" and state.get("healthy") == d and (prefix / "current").resolve() == root:
            return state
        window = getattr(a, "window", None)
        check_window(prefix, window)
        if window is not None:
            # A later automatic update must not silently retire the operator's schedule.
            for name in ("update_host.py", "release.py"):
                program = root / "scripts" / name
                require(program.is_file() and b"# millwright-update-windows-v1" in program.read_bytes().splitlines(),
                        "release lacks update window support", "version_failed")
        # First installation must work before Docker enrollment. An update
        # cannot replace a working release without a side-by-side full probe.
        full = (state.get("healthy") and state["healthy"] != d
                and not state.get("validation", {}).get(d, {}).get("commission"))
        proof = qualify(root, m, prefix, window) if full else probe(root, m)
        staged = encode(state) if window is not None else None
        state.setdefault("validation", {})[d] = {**state.get("validation", {}).get(d, {}), **proof}
        # Keep the independently installed bootstrap path available before
        # switching, including during the first activation.
        if not (prefix / "supervise.py").exists():
            atomic(prefix / "supervise.py", (root / "scripts/supervise.py").read_bytes())
        if not (prefix / "recovery.py").exists():
            atomic(prefix / "recovery.py", Path(__file__).read_bytes())
        check_window(prefix, window)
        state.update(validated=d, switch=dict(target=d, rollback=False))
        save()
        old = state.get("healthy")
        try:
            check_window(prefix, window)
        except Exception:
            # Keep the signed sequence and staged bytes. No switch or activation evidence.
            atomic(path, staged)
            raise
        switch(prefix, d)
        try:
            probe(prefix / "current", m)
        except Exception:
            if old:
                switch(prefix, old)
            else:
                (prefix / "current").unlink()
            del state["switch"]
            save()
            raise
        if old and old != d:
            state["previous"] = old
        state.update(active=d, healthy=d, pinned=False)
        state["versions"][d] = m
        # Keep the exact signed bytes with the successful activation. A monitor
        # can verify a patch or a pinned rollback without fetching a new feed.
        state.setdefault("attestations", {})[d] = dict(manifest=meta.hex(), signature=signature.hex())
        del state["switch"]
        save()
        return state


def main():
    os.umask(0o077)
    arg = argparse.ArgumentParser(description=__doc__)
    arg.add_argument("action", choices=("build", "install", "status", "trust", "revoke", "rollback", "recover", "watch"))
    arg.add_argument("--key", default=".signing/release.pem")
    arg.add_argument("--out", default="dist")
    arg.add_argument("--channel", choices=CHANNELS, default="stable")
    arg.add_argument("--lifetime", type=int, default=30 * 86400)
    arg.add_argument("--sequence", type=int)
    arg.add_argument("--feed")
    arg.add_argument("--trust")
    arg.add_argument("--prefix")
    arg.add_argument("--fingerprint")
    arg.add_argument("--failed", help="exact running digest for supervised rollback")
    arg.add_argument("--stage-only", action="store_true")
    arg.add_argument("--window", type=json.loads, help=argparse.SUPPRESS)
    arg.add_argument("--interval", type=int, default=3600)
    a = arg.parse_args()
    if a.action == "build":
        print(encode(build(a)).decode())
        return
    try:
        serve(a)
    except Exception as e:
        # For the program that called this one. The full message, which can name a path, stays on stderr.
        print(encode({"held": explain(e)}).decode(), flush=True)
        raise


def serve(a):
    require(a.prefix, "specify --prefix")
    p = Path(a.prefix).resolve()
    p.mkdir(exist_ok=True, parents=True)
    require(p.stat().st_uid == os.getuid() and p.stat().st_mode & 0o022 == 0, "insecure prefix")
    require(a.action != "watch" or not a.trust, "pin separately")
    while True:
        try:
            with (p / ".lock").open("a") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                print(encode(reconcile(a, p)).decode(), flush=True)
        except WindowClosed:
            print("window closed", flush=True)
            raise SystemExit(75)
        except Exception as e:
            if a.action != "watch":
                raise
            print("update held:", explain(e)["cause"], type(e).__name__, str(e), file=sys.stderr, flush=True)
        if a.action != "watch":
            return
        time.sleep(max(30, a.interval * random.uniform(0.9, 1.1)))


if __name__ == "__main__":
    main()
