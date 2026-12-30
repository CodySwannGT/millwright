"""engine-rs/shadow/metrics/key_unsafe.jsonl: an observation key readable by others."""
import os
import subprocess
from pathlib import Path

key = Path(os.environ["MW_HOME"]).resolve() / "keys" / "observations.pem"
subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", key], check=True, timeout=5)
key.chmod(0o644)
