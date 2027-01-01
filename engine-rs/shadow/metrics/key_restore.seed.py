"""engine-rs/shadow/metrics/key_restore.jsonl: a pinned observation key whose file is missing."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("metric_key", c.instance, dict(fingerprint="0" * 64), 0)
c.commit()
c.unlock()
c.close()
