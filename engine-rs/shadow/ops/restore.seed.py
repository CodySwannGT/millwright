"""Identity files for restore.jsonl on an otherwise fresh home. Every request is refused before a
temporary directory or decryption."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fixture import private_file  # noqa: E402

private_file("identity-open", "AGE-SECRET-KEY-SYNTHETIC\n", 0o644)
private_file("identity-dir-placeholder", "x\n")
