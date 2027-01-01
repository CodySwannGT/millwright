"""A product in several repositories, each with an issue list, for engine-rs/shadow/signals/lists.jsonl:
the project trusts more than one list, the same list twice is refused, and taking one away keeps the
last. No network: no route here reaches a provider. Clock: request N runs at 1767000000 + 10 * N."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("project", "multi", dict(project="multi", policy={}, repos={}, branch="main",
                               mirrors={"app": "/x/app", "lib": "/x/lib"}))
c.put("ticket_start", "multi", dict(project="multi", tickets="everything", ready=[], hold=[], authors=[], limits={},
                                    routes={"gh-lib": 1766000000, "jira": 1766000000, "other": 1766000000}))
c.unlock()
c.close()
