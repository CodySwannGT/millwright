"""Only a disputed page and tasks whose history is gone, on top of pages.seed.py."""
import os
import runpy
from pathlib import Path

C = runpy.run_path(str(Path(__file__).parent / "pages.seed.py"), run_name="__main__")["C"]
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
record = c.get("intake", "demo")
files = {k: v for k, v in record["files"].items() if k == "app/docs/theirs.md"}
lost = dict(repo="app", done=C["notes"], base="0" * 40, change="c", ask="Gone.")
tasks = [dict(lost, id="t-gone"), dict(lost, id="t-gone-2", change="d")]
c.put("intake", "demo", dict(record, files=files, tasks=tasks), record["rev"])
r = c.get("intake_round", "r-c")
c.put("intake_round", "r-c", dict(r, state="finished", ended=r["began"] + 100, read=r["pins"]), r["rev"])
c.unlock()
c.close()
