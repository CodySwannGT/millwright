"""State for exports.jsonl: a project (so restore is refused), an active attempt (so offboard must
drain first), and identity files. Every request is refused before an archive or tempdir exists."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fixture import FILES, context, private_file  # noqa: E402

private_file("identity", "AGE-SECRET-KEY-SYNTHETIC\n")
private_file("identity-open", "AGE-SECRET-KEY-SYNTHETIC\n", 0o644)
(FILES / "occupied.age").write_bytes(b"occupied")
c = context()
c.put("project", "demo", dict(branch="main", repos={}, mirrors={}, dependencies={}, project="demo", policy={}))
c.put("attempt", "at-1", dict(ticket="t-1", state="active"))
c.unlock()
c.close()
