"""Accept the parts of the smoke suite only if together they ran the whole list, every test once.

Arguments: a folder with the report of each part, and the sha256 of the package that they had to test. smoke.py writes a
report only after its part has passed.
"""
from collections import Counter
import json
from pathlib import Path
import sys


def faults(reports, package=None):
    """What is wrong with these reports. Names, not only numbers: one test twice would make up for a missing one."""
    if not reports:
        return ["No part has reported"]
    found, first = [], reports[0]
    numbers = sorted(r["part"] for r in reports)
    if numbers != list(range(1, first["parts"] + 1)) or any(r["parts"] != first["parts"] for r in reports):
        found.append(f"Expected {first['parts']} parts, and these reported: {numbers}")
    if any(r["listed"] != first["listed"] for r in reports):
        found.append("The parts were given different lists")
    for r in reports:
        if r["package"] != package:
            found.append(f"Part {r['part']} tested another package: {r['package']}")
    listed, chosen = Counter(first["listed"]), Counter(name for r in reports for name in r["chosen"])
    if missing := listed - chosen:
        found.append("In the list, but run by no part: " + ", ".join(sorted(missing)))
    if extra := chosen - listed:
        found.append("Not in the list, or run by more than one part: " + ", ".join(sorted(extra)))
    for r in reports:
        empty = [name for name in r["chosen"] if not any(case == name or case.startswith(name + ".") for case in r["ran"])]
        if empty:
            found.append(f"Part {r['part']} ran no test for: " + ", ".join(empty))
    if twice := [case for case, times in Counter(case for r in reports for case in r["ran"]).items() if times > 1]:
        found.append("Run more than once: " + ", ".join(sorted(twice)))
    return found


def main(folder, package=None):
    reports = sorted((json.loads(path.read_bytes()) for path in Path(folder).rglob("*.json")), key=lambda r: r["part"])
    for r in reports:
        print(f"Part {r['part']} of {r['parts']}: {len(r['ran'])} tests, {len(r['chosen'])} of {len(r['listed'])} entries in the list")
    if found := faults(reports, package):
        raise SystemExit("\n".join(found))
    print(f"Together: {sum(len(r['ran']) for r in reports)} tests, all {len(reports[0]['listed'])} entries in the list, each once")
    print(f"Package: {package}")
    print("If the parts take unequally long, put this into smoke_times.json:")
    print(json.dumps({module: took for r in reports for module, took in r["seconds"].items()}, sort_keys=True))


if __name__ == "__main__":
    main(*sys.argv[1:])
