"""Feed stored records and event chains from engine databases to mw-oracle.

Each database is copied with its WAL into a private temporary folder and opened there, so the
original is never touched and committed WAL pages are included. Use only quiescent, archived
databases: a checkpoint between the two copies could produce an inconsistent snapshot. Any database that cannot be read
fails the whole feed. The first line declares the exact counts that follow.
Usage: python3 -I feed.py DB... | mw-oracle"""
import json, shutil, sqlite3, sys, tempfile
from pathlib import Path

lines, texts, chains, events = [], 0, 0, 0
if len(sys.argv) < 2:
    sys.exit("name at least one database")
with tempfile.TemporaryDirectory() as tmp:
    for n, path in enumerate(sys.argv[1:]):
        src = Path(path)
        copy = Path(tmp) / f"{n}.db"
        shutil.copyfile(src, copy)
        for suffix in ("-wal",):
            if Path(str(src) + suffix).exists():
                shutil.copyfile(str(src) + suffix, str(copy) + suffix)
        db = sqlite3.connect(copy)
        for (data,) in db.execute("select data from records"):
            lines.append(json.dumps(["c", data])); texts += 1
        for row in db.execute("select kind,id,actor,at,data,prev,hash from events order by seq"):
            lines.append(json.dumps(["c", row[4]])); texts += 1
            lines.append(json.dumps(["e", *row])); events += 1
        lines.append(json.dumps(["end"])); chains += 1
        db.close()
print(json.dumps(["expect", texts, chains, events]))
for line in lines:
    print(line)
