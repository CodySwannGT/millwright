"""Measure one operator-selected Codex session. Only counters and explicit notes leave this process."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_usage import extract


def rpc(op, **args):
    request = dict(schema=1, op=op, args=args)
    if op.startswith("effort."):
        request["request"] = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    proc = subprocess.run([os.environ["MW_SESSION_BIN"], "rpc"], input=json.dumps(request), text=True,
                          capture_output=True, timeout=60)
    response = json.loads(proc.stdout)
    if not response["ok"]:
        sys.exit(response["reason"])
    return response["result"]


def collect(args):
    ticket, action, path = args.ticket, args.action, args.file
    if action == "start":
        return rpc("effort.start", ticket=ticket, mark=extract(path), revision=args.revision,
                   probability=args.probability, group=args.group,
                   tokens=dict(input=args.input, read=args.read, output=args.output))
    if action == "resume":
        return rpc("effort.resume", ticket=ticket, mark=extract(path), expected=args.expected,
                   packet=args.packet, probability=args.probability,
                   note=dict(kind=args.kind, summary=args.summary, evidence=args.evidence))
    watch = action == "watch"
    until = time.monotonic() + (args.seconds if watch else 0)
    stamp = None
    while True:
        item = rpc("record", kind="effort", id=ticket)
        if item["state"] != "active":
            if watch:
                return item
            sys.exit("inactive_meter")
        current = path.stat()
        changed = (current.st_size, current.st_mtime_ns)
        if stamp != changed:
            # Check the entire interval, including model switches and resets between readings.
            reading = extract(path, item["mark"], allow_same=True)
            mark = dict(model=reading["model"], stream=reading["stream"], counts=reading["end"])
            extra = {}
            if action == "pause":
                extra["note"] = dict(kind="next", summary=args.summary, evidence=args.evidence)
            if action == "seal":
                extra.update(tree=args.tree, build=args.build)
            if not watch or mark != item["mark"]:
                item = rpc("effort.advance", ticket=ticket, expected=item["rev"], mark=mark,
                           action="checkpoint" if watch else action, **extra)
            stamp = changed
        if not watch or time.monotonic() >= until:
            return item
        time.sleep(min(15, max(0, until-time.monotonic())))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("start", "watch", "checkpoint", "pause", "resume", "seal"):
        command = commands.add_parser(action)
        command.add_argument("--ticket", required=True)
        command.add_argument("--file", type=Path, required=True, help="Private local session JSONL")
        if action == "start":
            command.add_argument("--revision", type=int, required=True)
            command.add_argument("--group", required=True)
            for name in ("input", "read", "output"):
                command.add_argument("--"+name, type=int, required=True)
        if action in ("start", "resume"):
            command.add_argument("--probability", type=float, required=True, help="Delivery without recovery")
        if action == "watch":
            command.add_argument("--seconds", type=int, default=3600, help="Foreground watch limit (1–86400)")
        if action in ("pause", "resume"):
            command.add_argument("--summary", required=True)
            command.add_argument("--evidence", action="append", required=True)
        if action == "resume":
            command.add_argument("--kind", choices=("decision", "correction"), required=True)
            command.add_argument("--packet", required=True)
            command.add_argument("--expected", type=int, required=True, help="Paused effort revision")
        if action == "seal":
            command.add_argument("--tree", required=True, help="Reviewed full Git tree")
            command.add_argument("--build", required=True, help="Ticket used by the independent builder")
    args = parser.parse_args()
    if args.action == "watch" and not 1 <= args.seconds <= 86400:
        parser.error("watch for 1 to 86400 seconds")
    try:
        print(json.dumps(collect(args)))
    except (ValueError, KeyError, TypeError, OSError, AttributeError, subprocess.TimeoutExpired):
        sys.exit("Cannot confirm session counters or controller response. Read back the effort before retrying.")


if __name__ == "__main__":
    main()
