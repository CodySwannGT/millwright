"""Sign one independently verified, bounded batch. No network or controller access."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

here = Path(__file__).resolve().parent
sys.path[:0] = [str(here), str(here.parent / "engine")]
from core import Error, canonical, now, require, safe
from factory_common import unique, Invalid
from metric_exchange import sign_key
from outcome_evidence import fingerprint, parse


def page(key, project, producer, recipient, sequence, prior, events, complete):
    require(key.is_absolute() and key.resolve() == key and key.is_file()
            and key.stat().st_uid == os.getuid() and key.stat().st_nlink == 1
            and not key.stat().st_mode & 0o077, "private_observer_key_required")
    require((sequence == 1 and prior is None) or (sequence > 1 and fingerprint(prior)), "invalid_chain")
    require(isinstance(events, list) and len(events) <= 100, "invalid_batch")
    stamp = now()
    for event in events:
        parse(event, stamp)
    body = dict(schema=1, project=safe(project), source="evidence", producer=safe(producer),
                recipient=safe(recipient), sequence=sequence, prior=prior, at=stamp,
                complete=complete, events=events)
    return dict(project=project, envelope=sign_key(key, body))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--producer", required=True)
    parser.add_argument("--recipient", required=True)
    parser.add_argument("--sequence", type=int, required=True)
    parser.add_argument("--prior")
    parser.add_argument("--complete", action="store_true")
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(262145)
        require(len(raw) <= 262144, "oversize_batch")
        events = json.loads(raw, object_pairs_hook=unique)
        print(canonical(page(events=events, **vars(args))))
    except (Error, Invalid, ValueError, TypeError, OSError, RecursionError, subprocess.SubprocessError):
        parser.error("Check the private key, page chain and evidence fields")


if __name__ == "__main__":
    main()
