"""A real encrypted archive for seal.jsonl, made by Python from a separate source factory with
offline age keys (synthetic data only), and a private file in this home that the export refuses
after it releases the ledger. The archive's digest, file, keys and audit boundary are stored in a
`fixture` record that the first request reads, so later requests can quote them.

The source factory's writer fence (FILES/seal/src/.mw-fences) is transferred by a successful
restore: seal.twins gives each twin its own copy of it, and runs both twins at one path so the
paths a restore writes into records agree."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fixture import FILES, context  # noqa: E402

root = Path(sys.argv[1])
base = FILES / "seal"
shutil.rmtree(base, ignore_errors=True)
base.mkdir(parents=True, mode=0o700)
os.chmod(FILES, 0o700)
keys = {}
for name in ("key", "other"):
    path = base / f"{name}.txt"
    subprocess.run(["age-keygen", "-o", path], check=True, capture_output=True)
    os.chmod(path, 0o600)
    keys[name] = subprocess.run(["age-keygen", "-y", path], check=True, capture_output=True, text=True).stdout.strip()
source = base / "src"
source.mkdir(mode=0o700)
home = source / "home"


calls = [0]


def call(q):
    calls[0] += 1
    out = subprocess.run(
        [sys.executable, "-I", "-B", root / "engine-rs/shadow/python_entry.py", root / "engine"],
        input=json.dumps(dict(q, schema=1)), capture_output=True, text=True, check=True,
        env=dict(os.environ, MW_HOME=str(home), MW_SHADOW_SEED=f"seal-source-{calls[0]}"),
    )
    r = json.loads(out.stdout)
    assert r["ok"], r
    return r["result"]


call(dict(op="setup", args={}))
call(dict(op="project.create", args=dict(id="portal")))
call(dict(op="ticket.submit", args=dict(project="portal", title="verify", acceptance=["healthy"],
                                         verification=dict(healthy=["product"]), scope=["app.py"],
                                         authorized=True)))
(home / "intelligence" / "notes").mkdir(parents=True, exist_ok=True)
(home / "intelligence" / "notes" / "caf\u00e9.md").write_text("synthetic\n")
archive = base / "src.age"
receipt = call(dict(op="backup", args=dict(output=str(archive), recipient=keys["key"])))
(Path(os.environ["MW_HOME"]) / "repos" / "leak").mkdir(parents=True, exist_ok=True)
(Path(os.environ["MW_HOME"]) / "repos" / "leak" / ".env").write_text("SYNTHETIC=1\n")
c = context()
c.put("fixture", "archive", dict(
    file=str(archive), sha256=receipt["sha256"], identity=str(base / "key.txt"),
    other=str(base / "other.txt"), recipient=keys["key"], snapshot_audit=receipt["snapshot_audit"],
    output=str(base / "new.age"),
))
c.unlock()
c.close()
