"""Invitations, workers and invitation code files for enroll.jsonl. Successful invites and joins
draw secrets.token_hex, so only paths that end before a random secret is stored are compared."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fixture import NOW, context, private_file  # noqa: E402
from core import digest  # noqa: E402

for name in ("fresh", "used", "expired", "stale", "unknown"):
    private_file(f"code-{name}", f"{name}-code\n")
private_file("code-open", "fresh-code\n", 0o644)
c = context()
invitation = dict(expires=NOW + 3600, used=False, roles=["ci"], slots=2, prior=0)
c.put("invitation", digest("fresh-code"), dict(invitation, worker="w-new"))
c.put("invitation", digest("used-code"), dict(invitation, worker="w-used", used=True))
c.put("invitation", digest("expired-code"), dict(invitation, worker="w-exp", expires=NOW - 1))
c.put("invitation", digest("stale-code"), dict(invitation, worker="w-live"))
c.put("worker", "w-live", dict(enabled=True, qualified=True, roles=["ci"], generation=3, slots=1))
c.put("worker", "w-old", dict(enabled=False, qualified=False, roles=["ci"], generation=1, slots=1))
c.unlock()
c.close()
