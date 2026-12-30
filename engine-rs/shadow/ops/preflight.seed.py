"""Native profiles and sign-in evidence for preflight.jsonl. preflight runs read-only host probes
(sysctl, fdesetup, launchctl or their Linux counterparts, and `docker info` when docker is on
PATH)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fixture import NOW, context  # noqa: E402

c = context()
p = c.put("profile", "p-claude", dict(provider="claude", enabled=True, authorized=True, expires=NOW + 86400))
c.put("login", "p-claude", dict(revision=p["rev"], available=True, checked=NOW - 10))
p = c.put("profile", "p-codex", dict(provider="codex", enabled=True, authorized=True, expires=NOW + 86400))
c.put("login", "p-codex", dict(revision=p["rev"] + 1, available=True, checked=NOW - 10))
c.put("profile", "p-idle", dict(provider="codex", enabled=False, authorized=True, expires=NOW + 86400))
c.put("profile", "p-offline", dict(provider="offline", enabled=True))
c.unlock()
c.close()
