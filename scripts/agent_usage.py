"""Extract only cumulative usage for an explicitly selected Codex session.

Run mark and finish on the operator host. Never send a session file to a
controller. Treat provider counters as reported measurements, not invoices.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys


def counters(info):
    usage = info["total_token_usage"]
    row = {name: usage[key] for name, key in (
        ("input", "input_tokens"), ("read", "cached_input_tokens"), ("output", "output_tokens"))}
    if any(type(n) is not int or n < 0 for n in row.values()) or row["read"] > row["input"]:
        raise ValueError
    if usage.get("cache_write_input_tokens", 0) or usage.get("total_tokens") != row["input"] + row["output"]:
        raise ValueError
    row["input"] -= row["read"]
    return row


def extract(path, mark=None, *, allow_same=False):
    stream = model = previous = None
    found = mark is None
    with path.open("rb") as source:
        for line in source:
            if not line.endswith(b"\n"):
                raise ValueError
            item = json.loads(line)
            payload = item.get("payload", {})
            kind = item.get("type")
            if kind == "session_meta":
                if stream or not payload.get("id"):
                    raise ValueError
                stream = hashlib.sha256(("codex/" + payload["id"]).encode()).hexdigest()
            elif kind == "turn_context":
                model = payload.get("model")
            elif kind == "event_msg" and payload.get("type") == "token_count" and payload.get("info"):
                row = counters(payload["info"])
                if not model or not stream:
                    raise ValueError
                point = dict(stream=stream, model=model, counts=row)
                if mark and found and (model != mark["model"] or any(
                        n < previous["counts"][k] for k, n in row.items())):
                    raise ValueError
                if point == mark:
                    found = True
                previous = point
    if not previous or not found:
        raise ValueError
    if not mark:
        return previous
    if previous == mark and not allow_same:
        raise ValueError
    return dict(stream=stream, model=previous["model"], start=mark["counts"], end=previous["counts"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path)
    parser.add_argument("--since", type=Path)
    parser.add_argument("--ticket")
    parser.add_argument("--stage", choices=["plan", "implement", "review", "repair"])
    args = parser.parse_args()
    if not (bool(args.since) == bool(args.ticket) == bool(args.stage)):
        parser.error("use --since, --ticket and --stage together")
    try:
        result = extract(args.session, json.loads(args.since.read_bytes()) if args.since else None)
        if args.since:
            result.update(ticket=args.ticket, stage=args.stage)
        print(json.dumps(result))
    except (ValueError, TypeError, OSError, KeyError, AttributeError):
        sys.exit("Inconsistent, incomplete or unchanged usage. Check the selected file, interval and model.")


if __name__ == "__main__":
    os.umask(0o077)
    main()
