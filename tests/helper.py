import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIN = os.getenv("MW_BIN") or str(
    ROOT / ("bin/millwright" if (ROOT / "bin/millwright").exists() else "target/release/millwright")
)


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

    def rpc(self, q):
        start = time.monotonic()
        p = subprocess.run(
            [BIN, "rpc"],
            input=json.dumps(dict({"schema": 1}, **q)),
            env=dict(os.environ, MW_HOME=str(self.home)),
            capture_output=True,
            text=True,
            timeout=420,
        )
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

    def __call__(self, op, **args):
        r = self.rpc(dict(op=op, args=args))
        if not r["ok"]:
            raise AssertionError((op, r))
        return r["result"]

    def fail(self, op, **args):
        r = self.rpc(dict(op=op, args=args))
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
