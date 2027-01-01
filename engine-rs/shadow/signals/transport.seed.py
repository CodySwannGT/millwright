"""Routes to a fake provider on 127.0.0.1 for transport.jsonl. Synthetic data only; no network
beyond loopback. Starts engine-rs/shadow/signals/provider.py detached; it exits once no request
has come for 120 seconds. Both twins copy this home, so they share the provider's port.
"""
import os
import subprocess
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "engine"))
from core import Context, digest  # noqa: E402
import signals  # noqa: E402

provider = subprocess.Popen(
    [sys.executable, "-I", "-B", str(Path(__file__).with_name("provider.py")), os.devnull, "120"],
    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
)
port = int(provider.stdout.readline())
provider.stdout.close()
origin = f"http://127.0.0.1:{port}"

home = Path(os.environ["MW_HOME"]).resolve()
c = Context(home, "seed")
keys = home / "keys"
keys.mkdir(mode=0o700, exist_ok=True)
for name, value in (("k-token", "tok-123"), ("k-bot", "123:ABC/def")):
    path = keys / name
    path.write_text(value + "\n")
    os.chmod(path, 0o600)
c.put("project", "demo", dict(project="demo", policy={}, repos={}, mirrors={}))


def route(ident, provider, actions, **k):
    action = "integration:" + ident
    c.put("grant", "g-" + ident, dict(enabled=True, expires=4102444800, project="demo", action=action,
                                     actors=["owner"], file=k.pop("key", "k-token")))
    r = signals.plan(c, dict(dict(project="demo", id=ident, provider=provider, actions=actions, consent=True,
                                  origin=origin, credential="g-" + ident), **k))
    signals.save_route(c, r)


route("ghw", "github", ["sync", "issue", "check", "review", "pr", "deployment", "actions"],
      target="octo/widgets", nonproduction="staging", cost="zero")
route("ghl", "github", ["sync"], target="octo/widgets", label="bug")
route("ghe", "github", ["sync"], target="octo/empty")
route("gho", "github", ["sync"], target="octo/odd")
route("ghold", "github", ["sync"], target="Octo/Widgets")
route("lin", "linear", ["sync", "issue"], target="TEAM")
route("jira", "jira", ["sync", "issue"], target="PROJ")
route("slack", "slack", ["notify", "chat"], target="T1", channel="C1", members={"U1": "alice"})
route("teams", "teams", ["notify"], target="T1", channel="C1", members={"U1": "alice"}, thread="th1")
route("tg", "telegram", ["notify"], target="T1", channel="-100", members={"U1": "alice"}, key="k-bot")
route("raw", "datadog", ["intake"])
c.put("grant", "g-scope", dict(enabled=True, expires=4102444800, project="demo", action="integration:other",
                               actors=["owner"], file="k-token"))
r = c.need("route", "jira")
c.put("route", "jira-scope", dict(r, id="jira-scope", credential="g-scope"))
c.put("route", "jira-expired", dict(r, id="jira-expired", credential="g-expired"))
c.put("grant", "g-expired", dict(enabled=True, expires=1, project="demo", action="integration:jira-expired",
                                 actors=["owner"], file="k-token"))

# Tickets the previous reader imported, for a handoff that matches the provider's issues.
for number, title, closed, revision, body in (("1", "One", False, "2026-01-01T00:00:00Z", "b"),
                                              ("2", "Two spaced", True, "2026-01-02T00:00:00Z", "")):
    external = "ghold/" + number
    key = digest(["demo", external])
    c.put("ticket", "th" + number, dict(project="demo", state="ready", title=title, priority=0, dedup=key,
                                        external=external, tracker_revision=revision, external_closed=closed))
    c.put("source", key, dict(route="ghold", external=external, ticket="th" + number, revision=revision,
                              body_hash=digest(body)))
c.put("question", "q1", dict(project="demo", state="pending", audience=["alice"], tickets=["t1"],
                             question="Ship it?", rule="r1", fields=["answer"]))
c.put("question", "q2", dict(project="demo", state="pending", audience=["alice"], tickets=[],
                             question="please-500 now?", rule="r2", fields=[]))
c.unlock()
c.close()
