import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIN = os.getenv("MW_BIN") or str(
    ROOT / ("bin/millwright" if (ROOT / "bin/millwright").exists() else "target/release/millwright")
)


def reproduced_python():
    """The directory of the Python 3.14 the ports reproduce, or None. A differential runs the scripts
    on it: older versions differ in ways the ports need not follow (nesting limits, argparse text)."""
    exe = os.environ.get("MW_PYTHON314") or shutil.which("python3")
    if not exe:
        return None
    p = subprocess.run([exe, "-I", "-c", "import sys; print(sys.version_info[:2] == (3, 14))"],
                       capture_output=True, text=True, timeout=60)
    return str(Path(exe).parent) if p.stdout.strip() == "True" else None


@functools.cache
def entries_on():
    """The entry points outside dispatch that the binary under test runs in Rust (engine-rs/landing.json), as
    `millwright engine` reports them. Before its landing stage an entry point hands each command to its Python
    script unchanged, with nothing recorded (engine-rs/LANDING.md)."""
    with tempfile.TemporaryDirectory() as tmp:
        p = subprocess.run([BIN, "engine"], capture_output=True, text=True, timeout=60,
                           env=dict(PATH=os.environ["PATH"], HOME=tmp, MW_HOME=str(Path(tmp) / "home")))
    return frozenset(json.loads(p.stdout)["result"]["entries"])


def needs(what, there):
    """For a test that cannot run without an optional tool. `there` says whether it is there.

    A missing tool fails the test and is named. Otherwise a run looks complete although a part of it never ran. Only a
    person may say that this run goes without: MW_WITHOUT_TOOLS=1. Nothing in CI or in acceptance says that.
    """
    def wrap(test):
        said = f"Missing: {what}. Install it"
        try:
            if there():
                return test
        except subprocess.TimeoutExpired as e:
            said = f"{e.cmd[0]} does not answer, so nobody knows about {what}. Restart it"
        if os.getenv("MW_WITHOUT_TOOLS") == "1":
            return unittest.skip("without " + what)(test)
        def missing(self, *args, **kwargs):
            self.fail(f"{said}, or set MW_WITHOUT_TOOLS=1 to go without this test.")
        if isinstance(test, type):
            test.setUp = missing
            return test
        return functools.wraps(test)(missing)
    return wrap


def programs(*names):
    return needs(" and ".join(names), lambda: all(map(shutil.which, names)))


def image(name):
    """Whether Docker already has this image. A test never fetches one. Asked while the tests load, so not for long."""
    return bool(shutil.which("docker")) and not subprocess.call(
        ["docker", "image", "inspect", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)


class Factory:
    def __init__(self, home=None):
        frame = sys._getframe(1)
        self.test = "factory"
        while frame:
            obj = frame.f_locals.get("self")
            if hasattr(obj, "_testMethodName") and obj._testMethodName != "runTest":
                self.test = type(obj).__name__ + "." + obj._testMethodName
                break
            frame = frame.f_back
        self.tmp = tempfile.TemporaryDirectory() if home is None else None
        self.home = Path(home or self.tmp.name).resolve()
        self("setup")

    def _invoke(self, q, *, timeout=420):
        return subprocess.run(
            [BIN, "rpc"],
            input=json.dumps(dict({"schema": 1}, **q)),
            env=dict(os.environ, MW_HOME=str(self.home)),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def _report(self, q, expected):
        # A failed replay can carry private browser output even in an exception or a valid reply.
        start = time.monotonic()
        status = None

        def finish(failure, reply=None):
            reason = reply["reason"] if reply else failure
            if reply and reason not in (
                "ok", "wrong_audience", "invalid_design", "invalid_sample", "unavailable_surface",
                "executor_failed", "executor_unavailable", "missing_artifact", "excess_output", "internal",
                "transport", "timeout", "storage_pressure", "not_found", "wrong_instance", "request_conflict",
            ):
                reason = "other"
            state = reply["result"]["state"] if reply and reply["ok"] else None
            if state not in (
                None, "unlinked", "ambiguous", "history_unavailable", "new_intent", "unconfirmed_commitment",
                "superseded_intent", "incomplete", "corrected", "regression", "not_reproduced",
            ):
                state = "other"
            probe = None
            if reply and not reply["ok"] and status == 1 and isinstance(message := reply.get("message"), str):
                if reason == "executor_failed" and (match := re.fullmatch(
                    r"Browser replay (error|timeout|crash SIG[A-Z]{2,8}(?= at launch$)) at (launch|input|close|(?:light|dark)\.(?:context|content|selection|close))", message
                )):
                    probe = dict(stage=match[2], kind=match[1])
                elif reason == "executor_unavailable" and message == "node TimeoutExpired":
                    probe = dict(stage="node", kind="timeout")
            if path := os.getenv("MW_TRACE"):
                row = dict(test=self.test, elapsed=time.monotonic() - start, op="learning.report",
                           ok=bool(reply and reply["ok"]), reason=reason, request=None, instance=None,
                           result={"state": state} if state else None, failure=failure, exit=status)
                if probe:
                    row["probe"] = probe
                with open(path, "a") as log:
                    log.write(json.dumps(row) + "\n")
            if failure:
                detail = " stage={stage} kind={kind}".format(**probe) if probe else ""
                raise AssertionError(f"learning.report failure={failure} exit={status} reason={reason}{detail}") from None
            return reply

        try:
            p = self._invoke(q)
            status = p.returncode if -255 <= p.returncode <= 255 else "other"
            r = json.loads(p.stdout)
        except subprocess.TimeoutExpired:
            return finish("timeout")
        except OSError:
            return finish("process")
        except (ValueError, RecursionError):
            return finish("decode")
        if not isinstance(r, dict) or type(r.get("ok")) is not bool or not isinstance(r.get("reason"), str):
            return finish("envelope")
        if r["ok"] and not (
            isinstance(r.get("result"), dict) and isinstance(r["result"].get("state"), str) and r["result"]["state"]
        ):
            return finish("missing_state")
        if r["ok"] != (status == 0):
            return finish("exit_mismatch", r)
        if expected is not None and r["ok"] != expected:
            return finish("declined" if expected else "unexpected_success", r)
        return finish(None, r)

    def rpc(self, q, *, expected=None):
        if q.get("op") == "learning.report":
            return self._report(q, expected)
        start = time.monotonic()
        p = self._invoke(q)
        try:
            r = json.loads(p.stdout)
        except Exception:
            raise AssertionError((p.stdout, p.stderr))
        if os.getenv("MW_TRACE"):
            with open(os.environ["MW_TRACE"], "a") as f:
                f.write(
                    json.dumps(
                        dict(
                            test=self.test,
                            elapsed=time.monotonic() - start,
                            op=q["op"],
                            ok=r["ok"],
                            reason=r["reason"],
                            instance=r.get("instance"),
                            request=r.get("request"),
                            result=r.get("result")
                            if not any(
                                k in q["op"]
                                for k in [
                                    "secret",
                                    "join",
                                    "invite",
                                    "token",
                                    "vault",
                                    "credential",
                                    "access.grant",
                                    "preview",
                                    "review.",
                                    "gateway",
                                ]
                            )
                            else None,
                        )
                    )
                    + "\n"
                )
        if not r["ok"] and p.stderr:
            print(p.stderr)
        return r

    def _commission_probe(self, reply):
        # Commission commits its proofs before reporting a refusal. Read the first
        # unavailable executor once, before the test removes its private home.
        try:
            instance = reply["instance"]
            probes = json.loads(reply["message"])
            if not re.fullmatch("[a-f0-9]{32}", instance) or not isinstance(probes, list) or len(probes) != 3:
                return
            for index, probe in enumerate(probes, 1):
                if probe["state"] == "unavailable" and probe["reason"] == "executor_unavailable":
                    break
            else:
                return
            candidate = probe["candidate"]
            if not re.fullmatch("[a-f0-9]{32}", candidate):
                return
            # Never trace a proof. It can include the product's command, logs and files.
            request = dict(op="record", target=instance, args=dict(kind="proof", id=candidate))
            process = self._invoke(request, timeout=10)
            record = json.loads(process.stdout)
            if (process.returncode or record["ok"] is not True or record["reason"] != "ok"
                    or record["target"] != "record" or record["instance"] != instance):
                return
            proof = record["result"]
            if (proof["verifier"] != instance or proof["id"] != candidate or proof["passed"] is not False
                    or any(proof[key] != probe[key] for key in ("candidate", "state", "reason", "evidence"))):
                return
            match = re.fullmatch(
                r"(docker|node) (TimeoutExpired|FileNotFoundError|PermissionError|OSError)", proof["message"]
            )
            if not match:
                return
            product = "no_result"
            if proof["tests"] != []:
                test, = proof["tests"]
                if test["rule"] != "product" or test["state"] not in ("passed", "failed", "unavailable"):
                    return
                product = test["state"]
            return dict(commission_probe=index, executor=match[1], cause=match[2], product=product)
        except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, RecursionError):
            return  # Diagnostic readback must never replace the original assertion.

    def __call__(self, op, **args):
        r = self.rpc(dict(op=op, args=args), expected=True)
        if not r["ok"]:
            error = AssertionError((op, r))
            if op == "commission" and r.get("reason") == "qualification_failed":
                if detail := self._commission_probe(r):
                    error.add_note(json.dumps(detail, sort_keys=True))
            raise error
        return r["result"]

    def fail(self, op, **args):
        r = self.rpc(dict(op=op, args=args), expected=False)
        if r["ok"]:
            raise AssertionError((op, r))
        return r["reason"]

    def close(self):
        if self.tmp:
            self.tmp.cleanup()


def unpack(script, directory):
    """Run a recovery command's unpack line into a directory, check its digests and return the files."""
    lines = script.splitlines()
    line, = (x for x in lines if x.startswith("echo ") and " | base64 -d | /usr/bin/python3 -IBc " in x)
    line = line.replace("/usr/bin/python3", sys.executable).replace('"$d"', '"$1"')
    subprocess.run(["sh", "-c", line, "unpack", str(directory)], check=True)
    start = lines.index("sha256sum --check --status <<E")
    checks = dict(reversed(x.split("  $d/")) for x in lines[start + 1:lines.index("E", start)])
    files = {p.name: p.read_bytes() for p in Path(directory).iterdir()}
    assert set(files) == set(checks), (set(files), set(checks))
    for name, data in files.items():
        assert hashlib.sha256(data).hexdigest() == checks[name], name
    return files
