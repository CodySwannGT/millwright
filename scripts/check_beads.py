"""Optional local test with a real bd executable and an isolated embedded database."""

import os
from pathlib import Path
import subprocess
import tempfile
import json
from beads import project


def check():
    with tempfile.TemporaryDirectory() as path:
        graph = Path(path).resolve() / "work"
        row = dict(id="MW-7", external="issues/42", external_closed=False, title="Check inventory")
        def refresh():
            return project(graph, "example/shop", "issues", [row, dict(row, external="other/42")])

        def bd(*args):
            env = dict(PATH=os.environ["PATH"], HOME=str(graph), BD_DISABLE_METRICS="1",
                       DO_NOT_TRACK="1", DOLT_DISABLE_METRICS="true", BEADS_NO_AUTO_UPDATE="1")
            return json.loads(subprocess.check_output(["bd", "--sandbox", "--json", *args], cwd=graph, env=env))

        assert refresh()["created"] == 1
        assert refresh()["unchanged"] == 1
        parent, = bd("list", "--all")
        assert parent["external_ref"] == "https://github.com/example/shop/issues/42"
        assert not bd("ready")
        child = bd("create", "Check inventory regression", "--parent", parent["id"], "--description=Private")
        row.update(title="Updated", external_closed=True)
        assert refresh()["updated"] == 1
        assert refresh()["unchanged"] == 1
        assert "[closed] Updated" in bd("show", parent["id"])[0]["title"]
        assert bd("show", child["id"])[0]["status"] == "open"
        print("Verified reference identity, idempotence, closure and private child preservation")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O")
    os.umask(0o077)
    check()
