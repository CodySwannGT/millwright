#!/usr/bin/env python3
"""Check Millwright's committed source using the installed Python and JS parsers."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import guidance_facts
import quality_git
import quality_packs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="path to the Millwright checkout")
    args = parser.parse_args()
    revision, files, skipped = quality_git.snapshot(args.root)
    if skipped:
        raise RuntimeError("unexpected private path or link in Millwright")
    results = {}
    for name in ("python", "react"):
        proof = quality_packs.prove(name)
        findings = quality_packs.run(name, files)
        results[name] = dict(tool=proof["tool"], controls=len(proof["cases"]), findings=findings)
    documentation = {}
    drift = guidance_facts.scan({p: b.decode("utf-8") for p, b in files.items()}, documentation)
    print(json.dumps(dict(revision=revision, packs=results, documentation=documentation, drift=drift), indent=2))
    if drift:
        raise SystemExit("review documented source references")
    if any(f["severity"] == "error" for p in results.values() for f in p["findings"]):
        raise SystemExit("quality gate failed")


if __name__ == "__main__":
    main()
