"""engine-rs/shadow/metrics/key_link.jsonl: an observation key reached through a symbolic link."""
import os
import subprocess
from pathlib import Path

keys = Path(os.environ["MW_HOME"]).resolve() / "keys"
subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", keys / "real.pem"], check=True, timeout=5)
(keys / "real.pem").chmod(0o600)
(keys / "observations.pem").symlink_to("real.pem")
