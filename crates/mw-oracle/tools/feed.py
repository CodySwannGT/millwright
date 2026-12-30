"""Feed stored records and event chains from engine databases to the Rust oracle, read-only."""
import json, sqlite3, sys
for path in sys.argv[1:]:
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
        db.execute("select 1 from records limit 1").fetchall()
    except sqlite3.Error as e:
        print("skip", path, e, file=sys.stderr)
        continue
    for (data,) in db.execute("select data from records"):
        print(json.dumps(["c", data]))
    for row in db.execute("select kind,id,actor,at,data,prev,hash from events order by seq"):
        print(json.dumps(["c", row[4]]))
        print(json.dumps(["e", *row]))
    print(json.dumps(["end"]))
