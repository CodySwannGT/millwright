"""Hot artifacts for archive.jsonl: one referenced by a record, two unreferenced."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fixture import context  # noqa: E402

c = context()
c.blob(b"synthetic archive one\n")
referenced = c.blob(b"synthetic archive two\n")
c.blob(b"synthetic archive three\n")
c.put("note", "n-1", dict(artifact=referenced))
c.unlock()
c.close()
