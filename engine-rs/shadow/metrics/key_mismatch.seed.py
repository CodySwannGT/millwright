"""engine-rs/shadow/metrics/key_mismatch.jsonl: an observation key that does not match its pin."""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
c = Context(home, "seed")
key = home / "keys" / "observations.pem"
subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", key], check=True, timeout=5)
key.chmod(0o600)
c.put("metric_key", c.instance, dict(fingerprint="0" * 64), 0)
c.commit()
c.unlock()
c.close()
