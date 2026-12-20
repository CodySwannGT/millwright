"""Explicit, no-metering native nonproduction check using a dedicated agent volume."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--profile", required=True, type=Path)
    ap.add_argument("--dedicated-test-account", action="store_true", required=True)
    ap.add_argument(
        "--binary", default=str(Path(__file__).resolve().parents[1] / "target/release/millwright")
    )
    opts = ap.parse_args()
    p = json.loads(opts.profile.read_text())
    if (
        p.get("provider") not in ("codex", "claude")
        or p.get("metered")
        or not p.get("authorized")
        or not p.get("volume")
        or not p.get("network")
    ):
        ap.error("require an explicitly authorized dedicated native profile, volume and restricted network")
    with tempfile.TemporaryDirectory() as home:

        def call(op, **kw):
            pr = subprocess.run(
                [opts.binary, op, "-"],
                input=json.dumps(kw),
                text=True,
                capture_output=True,
                env=dict(os.environ, MW_HOME=home),
                timeout=600,
            )
            answer = json.loads(pr.stdout)
            if not answer["ok"]:
                raise RuntimeError(answer["reason"])
            return answer["result"]

        call("setup")
        call("profile.put", **p)
        probe = call("profile.probe", id=p["id"])
        if not probe["available"]:
            raise RuntimeError("native login unavailable")
        check = dict(
            id="presence",
            cwd="app",
            argv=[
                "python3",
                "-ISc",
                "from pathlib import Path; assert Path('NOTICE.txt').read_text().strip()=='Ready';print('observed')",
            ],
            cases=["observed"],
        )
        call("project.create", id="synthetic", policy=dict(checks=[check]))
        t = call(
            "ticket.submit",
            title="Create app/NOTICE.txt containing only Ready. Do not modify anything else.",
            project="synthetic",
            scope=["app/NOTICE.txt"],
            acceptance=["Ready"], verification={"Ready": ["presence"]},
            profile=p["id"],
            authorized=True,
            budget=dict(cash=0, seconds=300),
            max_attempts=1,
        )
        result = call("run", ticket=t["id"], until="verify")
        ok = result["state"] == "integrating"
        print(
            json.dumps(
                dict(
                    provider=p["provider"],
                    version=probe["version"],
                    passed=ok,
                    evidence=result.get("evidence"),
                )
            )
        )
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
