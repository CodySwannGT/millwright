"""A live, read-only view of the factory for the operator's Rex session."""

import json
import os
from pathlib import Path
import shutil
import sys
import textwrap
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import console_host as host
from factory_host import rpc

# A phone wraps this row, so any whitespace can separate its words.
BEACON = r"Live\s+([0-9a-f]{8})\s+\S+\s+\S+\s+UTC\s+\((\d+)\)\s+event\s+(\d+)"
WATCHED, IDLE = 15, 60
DONE = ("completed", "closed", "cancelled", "rejected")


def clean(value, limit=200):
    """Imported titles are untrusted. Never pass terminal control sequences to the operator's screen."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(value))
    return " ".join(text.split())[:limit]


def wrap(row, width):
    """Wrap at spaces so a narrow screen loses nothing. Indent the rest of a row under its start."""
    indent = "  " if row.startswith("  ") else ""
    return textwrap.wrap(clean(row, 400), max(20, width), initial_indent=indent, subsequent_indent=indent + "  ",
                         break_on_hyphens=False) or [""]


def age(seconds):
    seconds = max(0, int(seconds))
    for size, name in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{name}"
    return f"{seconds}s"


def read():
    status = rpc("status")
    health = rpc("health", controller=True)
    events = rpc("history", tail=40)
    return dict(
        now=int(time.time()), instance=status["instance"], queue=status["queue"],
        tickets={t["id"]: t for t in rpc("list", kind="ticket")},
        attempts=[x for x in rpc("list", kind="attempt") if x["state"] == "active"],
        questions=[q for q in rpc("list", kind="question") if q["state"] == "pending"],
        alerts=[a[0] for a in health["alerts"]], short=[x["say"] for x in health.get("machine", {}).get("short", [])],
        events=[dict(seq=e["seq"], at=e["at"], kind=e["kind"], id=e["id"], state=(
            e["data"]["body"].get("state") if isinstance(e["data"]["body"], dict) else None)) for e in events])


def unfinished(v):
    """The queue keeps every ticket. Leave out the ones that no longer need work."""
    return [q for q in v["queue"] if q["state"] not in DONE
            and not v["tickets"].get(q["ticket"], {}).get("external_closed")]


def lines(v, width=80, height=24, failed=False):
    """Put the evidence of a current view first, where a small window cannot crop it."""
    now, instance = v["now"], v["instance"]
    head = v["events"][-1]["seq"] if v["events"] else 0
    stamp = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(now))
    out = [f"Live {instance['uuid'][:8]} {stamp} ({now}) event {head}",
           *(["The controller is not answering. This view is out of date."] if failed else []),
           " · ".join(("PAUSED " + instance.get("pause_reason", "") if instance.get("paused") else "Admissions open",
                       "automatic dispatch" if instance["autonomous"] else "manual dispatch",
                       f"{len(v['attempts'])} of {instance['slots']} slots busy",
                       "alerts: " + ", ".join(v["alerts"]) if v["alerts"] else "healthy")),
           *v.get("short", [])]

    def section(name, rows, empty=None, total=None):
        if rows or empty:
            out.extend(["", f"{name} ({total or len(rows)})" if rows else empty])
            out.extend("  " + row for row in rows)
            if total and total > len(rows):
                out.append(f"  and {total - len(rows)} more")

    def title(key):
        return v["tickets"].get(key, {}).get("title", "")

    busy = {x["ticket"] for x in v["attempts"]}
    section("RUNNING", [f"{x['ticket']}  {v['tickets'].get(x['ticket'], {}).get('state', 'active')}  "
                        f"{age(now - x['started'])}  {title(x['ticket'])}" for x in v["attempts"]], "Nothing is running.")
    section("QUESTIONS FOR YOU", [q["question"] for q in v["questions"]])
    waiting = [q for q in unfinished(v) if q["ticket"] not in busy]
    shown = 12
    section("WAITING", [f"{q['ticket']}  {q['state']}  {title(q['ticket'])}"
                        + (f"  [{', '.join(q['reasons'][:3])}]" if q["reasons"] else "  [ready to start]")
                        for q in waiting[:shown]], total=len(waiting))
    recent = [f"{time.strftime('%H:%M:%S', time.gmtime(e['at']))}  {e['kind']} {e['id']}"
              + (f"  {e['state']}" if e["state"] else "") for e in v["events"]]
    section("RECENT EVENTS", recent[::-1][:max(3, height - len(out) - 3)])
    return [part for row in out for part in wrap(row, width)][:max(2, height - 1)]


def draw(rows):
    # Without automatic wrapping, a wide character cannot push the first row off the screen.
    sys.stdout.write("\x1b[?25l\x1b[?7l\x1b[H" + "".join(row + "\x1b[K\r\n" for row in rows) + "\x1b[J")
    sys.stdout.flush()


def watched():
    made = (host.load("sessions.json") or {}).get("observe")
    shown = host.rex("client", "ls", "-s", made["session"], "--json") if made else None
    return bool(shown and shown.returncode == 0 and json.loads(shown.stdout)["clients"])


def main():
    with host.exclusive("observe"):
        _display()


def _display():
    # The alternate screen keeps no scrollback. Resizing a phone cannot leave an old first row to be read as current.
    sys.stdout.write("\x1b[?1049h")
    view, failed, last = None, False, 0
    while True:
        # Refresh often only while someone is attached. Small hosts have few CPU credits.
        gap = WATCHED if not view or watched() else IDLE
        if not last or time.monotonic() - last >= gap:
            last = time.monotonic()
            try:
                view, failed = read(), False
            except Exception:
                # Keep the last beacon. Its age reports the outage to a person and to readiness.
                failed = True
        size = shutil.get_terminal_size()
        draw(lines(view, size.columns, size.lines, failed) if view else ["Waiting for the controller."])
        drawn = time.monotonic()
        while time.monotonic() - drawn < 5 and shutil.get_terminal_size() == size:
            time.sleep(0.5)


if __name__ == "__main__":
    os.umask(0o077)
    main()
