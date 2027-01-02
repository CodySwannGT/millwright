"""Build the tree of each release in the Rust engine's landing series and measure it (engine-rs/LANDING.md).

Usage: python3 -I -B engine-rs/tools/landing.py PUBLISHED MAIN [HEAD]

PUBLISHED is the published version the first release is compared with, MAIN the commit of main the branch was last
merged with, and HEAD the branch (default HEAD). Each release's tree is PUBLISHED with every file of its group and the
groups before it, as HEAD has them. A module's code comes with the foundation; the tests at the end of its file come with
its group, with its vectors. The size of a release is `git diff --binary` as .github/previous.py hands it to the
published program, against the release before and against PUBLISHED. Writes nothing but blobs and trees to the object
database, and a temporary index beside it.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
OPS = "engine-rs/mw-engine/src/ops/"
TESTS = "#[cfg(test)]\nmod tests"


def git(*args, data=None, env=None):
    return subprocess.run(["git", "-C", str(ROOT), *args], input=data, capture_output=True, check=True,
                          env=dict(os.environ, **(env or {}))).stdout


def changed(a, b):
    return [n for n in git("diff", "--name-only", "--no-renames", "-z", a, b).decode().split("\0") if n]


def size(a, b):
    return len(git("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--binary", a, b, "--"))


def group_of(name, groups, modules):
    """Which release brings this file: a listed pattern first, then the module that the file is named after."""
    for group in groups:
        if any(re.fullmatch(pattern, name) for pattern in group["files"]):
            return group["name"]
    if name.startswith(OPS):
        return groups[0]["name"]
    stem = Path(name).stem
    if name.startswith(("engine-rs/mw-engine/vectors/", "engine-rs/mw-engine/tests/vectors/")):
        stem = stem.removeprefix("gen_")
    elif name.startswith("engine-rs/mw-engine/tests/") and "/vectors/" not in name:
        stem = re.sub(r"_python$|_helpers$", "", stem)
    elif name.startswith("engine-rs/shadow/") and name.count("/") >= 3:
        stem = name.split("/")[2]
    else:
        return None
    return modules.get(stem)


def without_tests(text):
    at = text.find(TESTS)
    return text if at < 0 else text[:at].rstrip("\n") + "\n"


def owners(head):
    """Each ported owner in HEAD: the operations it serves and the operations it may call (ops/mod.rs)."""
    found = {}
    for name in git("ls-tree", "--name-only", head, OPS).decode().split():
        text = git("cat-file", "blob", f"{head}:{name}").decode()
        block = re.search(r"pub const OWNER: (?:super::)?Owner = (?:super::)?Owner \{(.*?)\n\};", text, re.S)
        if not block:
            continue
        body = re.sub(r"//[^\n]*", "", block.group(1))

        def names(field, end):
            value = re.search(rf"{field}: (.*?),\s*{end}", body, re.S).group(1).strip()
            if re.fullmatch(r"[A-Z_]+", value):
                value = re.search(rf"(?:const|static) {value}: [^=]*= &?\[(.*?)\];", text, re.S).group(1)
            return re.findall(r'"([^"]+)"', value)

        found[Path(name).stem] = (names("ops", "calls"), names("calls", "handle"))
    return found


def served_by_release(groups, head):
    """The operations each release adds to those Rust serves: `ops::served` over the owners of the groups so far."""
    table = owners(head)
    owner_of = {op: module for module, (ops, _) in table.items() for op in ops}
    modules, before, added = set(), set(), []
    for group in groups:
        modules |= {m for m in group["modules"] if m in table}

        def served(op):
            seen, stack = set(), [op]
            while stack:
                step = stack.pop()
                if step in seen:
                    continue
                seen.add(step)
                if owner_of.get(step) not in modules:
                    return False
                stack += table[owner_of[step]][1]
            return True

        now = {op for op in owner_of if served(op)}
        added.append(sorted(now - before))
        before = now
    if before != set(owner_of):
        raise SystemExit(f"Landing: never served in Rust: {sorted(set(owner_of) - before)}")
    return added


def main(published, merged, head="HEAD"):
    groups = json.loads((ROOT / "engine-rs/landing.json").read_text())["groups"]
    modules = {m: g["name"] for g in groups for m in g["modules"]}
    present = {Path(n).stem for n in git("ls-tree", "--name-only", head, OPS).decode().split()}
    missing = sorted(present - set(modules))
    port = changed(merged, head)
    loose = [n for n in port if group_of(n, groups, modules) is None]
    if missing or loose:
        raise SystemExit(f"Landing: no group for modules {missing} and files {loose}")
    rows, before = [], published
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(GIT_INDEX_FILE=str(Path(tmp) / "index"))
        for n, group in enumerate(groups):
            live = {g["name"] for g in groups[:n + 1]}
            git("read-tree", published, env=env)
            entries = []
            for name in port:
                if group_of(name, groups, modules) not in live:
                    continue
                listed = git("ls-tree", head, "--", name).decode().split()
                if not listed:
                    entries.append(f"0 {'0' * 40}\t{name}")
                    continue
                mode, blob = listed[0], listed[2]
                if name.startswith(OPS) and name.endswith(".rs") and modules.get(Path(name).stem) not in live:
                    text = git("cat-file", "blob", blob).decode()
                    blob = git("hash-object", "-w", "--stdin", data=without_tests(text).encode()).decode().strip()
                entries.append(f"{mode} {blob}\t{name}")
            git("update-index", "--index-info", data=("\n".join(entries) + "\n").encode(), env=env)
            tree = git("write-tree", env=env).decode().strip()
            two_back = rows[-2]["tree"] if len(rows) > 1 else published
            rows.append(dict(group=group["name"], tree=tree, files=len(changed(before, tree)),
                             over_previous=size(before, tree), over_two_back=size(two_back, tree),
                             over_published=size(published, tree)))
            before = tree
    for row, ops in zip(rows, served_by_release(groups, head)):
        row["ops"] = ops
    rest = size(before, head)
    for row in rows:
        print(f"{row['group']:15} {row['over_previous'] / 2**20:6.2f} MiB over the previous release, "
              f"{row['over_two_back'] / 2**20:6.2f} MiB over the one before it, "
              f"{row['over_published'] / 2**20:6.2f} MiB over {published[:12]}, {row['files']} files, tree {row['tree'][:12]}")
        if row["ops"]:
            print(f"    {len(row['ops'])} operations served in Rust from here: {' '.join(row['ops'])}")
    print(f"What the last release leaves out of {head}: {rest / 2**20:.2f} MiB, main's own changes since {published[:12]}")
    return rows


if __name__ == "__main__":
    main(*sys.argv[1:])
