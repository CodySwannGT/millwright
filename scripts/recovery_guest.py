"""Run only inside the isolated rehearsal container. Inputs arrive through stdin."""

import base64
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys


def check(condition):
    if not condition:
        raise RuntimeError("restore verification failed")


def main():
    os.umask(0o077)
    root = Path("/tmp/drill")
    root.mkdir()
    home = root / "controller"
    os.environ.update(MW_HOME=str(home), HOME=str(root))
    os.chdir(root)
    msg = json.loads(sys.stdin.buffer.readline(32768))
    identity = root / "key"
    identity.write_text(msg["identity"])
    archive = root / "archive.age"
    with archive.open("xb") as f:
        shutil.copyfileobj(sys.stdin.buffer, f)
    sealed = base64.b64decode(msg["marker"], validate=True)
    binding = json.loads(subprocess.check_output(["age", "-d", "-i", identity], input=sealed))
    check(re.fullmatch("[0-9a-f]{32}", binding["name"]) and re.fullmatch("[0-9a-f]{64}", binding["marker"]))
    authority = Path("/srv/millwright/.mw-fences") / binding["name"]
    authority.parent.mkdir()
    authority.write_text(binding["marker"])

    def call(*args):
        result = json.loads(subprocess.check_output(["millwright", *args]))
        check(result["ok"])
        return result["result"]

    check(call("setup")["uuid"] != msg["controller"])
    result = call("restore", "--file", archive, "--identity", identity, "--sha256", msg["sha256"])
    identity.unlink()
    check(result["source"] == msg["sha256"] and result["instance"] == msg["controller"])
    check(authority.read_text() != binding["marker"])
    s = call("status")["instance"]
    check(s["uuid"] == msg["controller"] and s["paused"] and not s["autonomous"])
    audit = call("audit", "verify")
    with sqlite3.connect(home / "state.db") as db:
        check(db.execute("pragma integrity_check").fetchone()[0] == "ok")
        check(db.execute("select count(*) from events").fetchone()[0] == audit["count"] > 0)
    for kind, field in (("worker", "qualified"), ("route", "enabled"), ("grant", "enabled")):
        check(not any(item[field] for item in call("list", "--kind", kind)))
    check(not any(item["state"] == "active" for item in call("list", "--kind", "attempt")))
    print(json.dumps(dict(controller=s["uuid"], sha256=result["source"], events=audit["count"],
                          uncertain=len(result["uncertain"]), detached=len(result["detached"]), paused=True)))


if __name__ == "__main__":
    main()
