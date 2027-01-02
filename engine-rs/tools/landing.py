"""Build the tree of each release in the Rust engine's landing series and measure it (engine-rs/LANDING.md).

Usage: python3 -I -B engine-rs/tools/landing.py PUBLISHED MAIN [HEAD] [--take-in BINARY] [--json FILE] [--plan]

PUBLISHED is the published version the first release is compared with, MAIN the commit of main the branch was last
merged with, and HEAD the branch (default HEAD). Each release's tree is PUBLISHED with every file of its group and the
groups before it, as HEAD has them, and `engine-rs/stage` naming its group: the build switches on that group and the
ones before it (mw-engine/build.rs). A module's code comes with the foundation; the tests at the end of its file come
with its group, with its vectors. So do the tests of each other file a group lists under `tests`.

The size of a release is the request that .github/previous.py sends the published program: `git diff --binary` inside
JSON with ASCII escapes. Every release must stay under TARGET over the release before it and over the one before that,
so that a release can be skipped. With --take-in, the published program at BINARY (an installed `bin/millwright`) takes
in each release as previous.py has it take in a candidate, and must refuse nothing. --json writes the table.

LANDING.md's table of releases and its lists of the operations each release serves are generated: the text between
`<!-- landing.py: NAME -->` and `<!-- /landing.py -->`. The tool fails when HEAD's lists differ from what it derives.
--plan rewrites those blocks of engine-rs/LANDING.md in the working tree, the table with the sizes just measured.

Writes nothing else but blobs, trees and commits to the object database, and a temporary index beside it.
"""
from itertools import takewhile
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
OPS = "engine-rs/mw-engine/src/ops/"
TESTS = re.compile(r"#\[cfg\(test\)\]\n(?:pub(?:\([a-z: ]+\))? )?mod tests\b")
STAGE = "engine-rs/stage"
TARGET = 10 * 2**20
# Requests `dispatch` hands to Python whatever the stage (mw-engine/src/lib.rs): the service poll's operation and
# the ones kept with Python on purpose, and those only a restricted worker sends.
PYTHON_ONLY = {"health", "tick", "worker.capacity", "worker.chunk", "setup"}
RESTRICTED = {"worker.pull", "worker.checkout", "worker.heartbeat", "worker.return"}
TAKE_IN = "Take in this source"
PLAN = "engine-rs/LANDING.md"
BLOCK = re.compile(r"(<!-- landing\.py: ([a-z_ ]+) -->\n)(.*?)(<!-- /landing\.py -->)", re.S)


def git(*args, data=None, env=None):
    return subprocess.run(["git", "-C", str(ROOT), *args], input=data, capture_output=True, check=True,
                          env=dict(os.environ, **(env or {}))).stdout


def changed(a, b):
    return [n for n in git("diff", "--name-only", "--no-renames", "-z", a, b).decode().split("\0") if n]


DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames")


def request(a, b):
    """The `ticket.submit` request previous.py sends to take in b over a: its size in bytes, and the patch."""
    paths = git(*DIFF, "--name-only", "-z", a, b, "--").decode().split("\0")[:-1]
    if not paths:
        return 0, ""
    raw = git(*DIFF, "--binary", a, b, "--")
    try:
        patch = raw.decode()
    except UnicodeDecodeError as error:
        raise SystemExit(f"Landing: {a[:12]}..{b[:12]} is not UTF-8 at byte {error.start}") from None
    args = dict(project="source", title=TAKE_IN, scope=["app/" + p for p in paths], authorized=True,
                acceptance=[TAKE_IN], verification={TAKE_IN: dict(path="app/" + paths[0], equals="")},
                edits=[{"app": patch}])
    return len(json.dumps(dict(schema=1, op="ticket.submit", args=args)).encode()), patch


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


ITEM = re.compile(r"(?:pub(?:\([a-z]+\))? )?(?:fn|struct|enum|type|const|static|impl|trait|use|mod|macro_rules!)\b")


def without_tests(text, name="file"):
    """The file up to its tests. Code after them would be cut with them, so that fails here, before a build does."""
    found = TESTS.search(text)
    if not found:
        return text
    at = found.start()
    lines = text[at:].split("\n")
    for n, line in enumerate(lines[2:], 2):
        if ITEM.match(line):
            above = list(takewhile(lambda x: x.startswith(("#[", "///", "//!")), reversed(lines[:n])))
            if not any("test" in x for x in above if x.startswith("#[")):
                raise SystemExit(f"{name}: `{line}` comes after `mod tests`, which the cut leaves out. Move it above.")
    return text[:at].rstrip("\n") + "\n"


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


def catalog(head):
    """Every operation of engine/operations.py at HEAD."""
    text = git("cat-file", "blob", f"{head}:engine/operations.py").decode()
    return set(re.findall(r'^\s+"([a-z][a-z0-9_.]*)": "', text, re.M))


def served_by_release(groups, head, unowned):
    """What each release switches on: the operations `ops::served` allows at its start in that stage, less those
    `dispatch` always hands to Python. Some of them can still reach, partway, an operation of a later group and
    then go to Python before any effect (`held`); Checks' stage runs count those (engine-rs/tools/stages.py)."""
    table = owners(head)
    owner_of = {op: module for module, (ops, _) in table.items() for op in ops}
    missing = sorted(op for op in catalog(head) - set(owner_of)
                     if not any(re.fullmatch(pattern, op) for pattern in unowned))
    if missing:
        raise SystemExit(f"Landing: no Rust owner and no reason in landing.json's `unowned`: {missing}")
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
        added.append(dict(served=sorted(now - before - PYTHON_ONLY - RESTRICTED),
                          python=sorted((now - before) & PYTHON_ONLY),
                          restricted=sorted((now - before) & RESTRICTED)))
        before = now
    if before != set(owner_of):
        raise SystemExit(f"Landing: never served in Rust: {sorted(set(owner_of) - before)}")
    return added


def mib(n):
    return f"{n / 2**20:.2f}"


def generated(rows, head, published, merged):
    """LANDING.md's generated blocks: the table of releases, and for each release the operations it serves."""
    table = [f"Sizes are MiB of the request previous.py sends, measured at {head[:12]} against {published[:12]} and "
             f"main {merged[:12]}.", "",
             "| # | Stage | Over the release before | Over the one before that | Files | Entry points switched on "
             "| Operations served from here |", "|---|---|---|---|---|---|---|"]
    for n, row in enumerate(rows, 1):
        table.append(f"| {n} | {row['group']} | {mib(row['over_previous'])} | {mib(row['over_two_back'])} | "
                     f"{row['files']} | {', '.join(row['entries']) or '–'} | {len(row['ops']['served'])} |")
    blocks = {"table": "\n".join(table)}
    for row in rows:
        ops = row["ops"]
        text = ["**Operations served:** " + (", ".join(f"`{o}`" for o in ops["served"]) or "none") + "."]
        if ops["python"]:
            text.append("Owned here, but always Python's (`Decline::PythonOnly`): "
                        + ", ".join(f"`{o}`" for o in ops["python"]) + ".")
        if ops["restricted"]:
            text.append("Owned here, but only restricted workers send them, so Python serves them: "
                        + ", ".join(f"`{o}`" for o in ops["restricted"]) + ".")
        blocks["ops " + row["group"]] = "\n".join(text)
    return blocks


def plan_text(text, blocks, table=True):
    """`text` with its generated blocks replaced; the table only if `table`."""
    found = [m.group(2) for m in BLOCK.finditer(text)]
    if sorted(found) != sorted(blocks):
        raise SystemExit(f"Landing: LANDING.md's generated blocks are {sorted(found)}, not {sorted(blocks)}")

    def one(m):
        if m.group(2) == "table" and not table:
            return m.group(0)
        return m.group(1) + blocks[m.group(2)] + "\n" + m.group(4)

    return BLOCK.sub(one, text)


def take_in(binary, published, commit, folder):
    """previous.py's `source`: the published program commits the change from `published` (the release before) to
    `commit` in a project of its own, or names what it refuses."""
    sys.path.insert(0, str(ROOT / ".github"))
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import previous
    finally:
        del sys.path[:2]
    repo = folder / "source.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", repo], check=True)
    subprocess.run(["git", "-C", repo, "fetch", "-q", ROOT.as_uri(), f"{published}:refs/heads/main",
                    f"{commit}:refs/heads/candidate"], check=True)
    paths = changed(published, commit)
    take = previous.client(binary, folder / "home")
    take("setup")
    take("project.adopt", id="source", repos={"app": str(repo)}, policy={"static_only": True})
    patch = request(published, commit)[1]
    ticket = take("ticket.submit", project="source", title=TAKE_IN, scope=["app/" + p for p in paths],
                  authorized=True, acceptance=[TAKE_IN],
                  verification={TAKE_IN: dict(path="app/" + paths[0], equals="")}, edits=[{"app": patch}])
    take("run", ticket=ticket["id"], until="commit")


def main(argv):
    options = {}
    if "--plan" in argv:
        argv.remove("--plan")
        options["--plan"] = True
    for flag in ("--take-in", "--json"):
        if flag in argv:
            at = argv.index(flag)
            options[flag] = argv[at + 1]
            del argv[at:at + 2]
    published, merged, head = (argv + ["HEAD"])[:3] if len(argv) >= 2 else sys.exit(__doc__)
    head = git("rev-parse", head).decode().strip()
    plan = json.loads(git("cat-file", "blob", f"{head}:engine-rs/landing.json"))
    groups = plan["groups"]
    modules = {m: g["name"] for g in groups for m in g["modules"]}
    present = {Path(n).stem for n in git("ls-tree", "--name-only", head, OPS).decode().split()}
    missing = sorted(present - set(modules))
    port = changed(merged, head)
    loose = [n for n in port if group_of(n, groups, modules) is None]
    if missing or loose:
        raise SystemExit(f"Landing: no group for modules {missing} and files {loose}")
    # Which group brings the tests at the end of a file, if not the group that brings the file.
    tested = {name: g["name"] for g in groups for name in g.get("tests", [])}
    for name in port:
        if name.startswith(OPS) and name.endswith(".rs") and Path(name).stem in modules:
            tested.setdefault(name, modules[Path(name).stem])
    rows, before = [], published
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(GIT_INDEX_FILE=str(Path(tmp) / "index"))
        for n, group in enumerate(groups):
            live = {g["name"] for g in groups[:n + 1]}
            git("read-tree", published, env=env)
            entries = []
            for name in port:
                if group_of(name, groups, modules) not in live or name == STAGE:
                    continue
                listed = git("ls-tree", head, "--", name).decode().split()
                if not listed:
                    entries.append(f"0 {'0' * 40}\t{name}")
                    continue
                mode, blob = listed[0], listed[2]
                if tested.get(name, group_of(name, groups, modules)) not in live:
                    text = git("cat-file", "blob", blob).decode()
                    blob = git("hash-object", "-w", "--stdin", data=without_tests(text, name).encode()).decode().strip()
                entries.append(f"{mode} {blob}\t{name}")
            stage = git("hash-object", "-w", "--stdin", data=(group["name"] + "\n").encode()).decode().strip()
            entries.append(f"100644 {stage}\t{STAGE}")
            git("update-index", "--index-info", data=("\n".join(entries) + "\n").encode(), env=env)
            tree = git("write-tree", env=env).decode().strip()
            commit = git("commit-tree", tree, "-p", before if rows else published, "-m",
                         f"Landing release {n + 1}: {group['name']}",
                         env=dict(GIT_AUTHOR_NAME="landing", GIT_AUTHOR_EMAIL="landing@invalid",
                                  GIT_COMMITTER_NAME="landing", GIT_COMMITTER_EMAIL="landing@invalid",
                                  GIT_AUTHOR_DATE="2026-01-01T00:00:00Z",
                                  GIT_COMMITTER_DATE="2026-01-01T00:00:00Z")).decode().strip()
            two_back = rows[-2]["commit"] if len(rows) > 1 else published
            rows.append(dict(group=group["name"], tree=tree, commit=commit, files=len(changed(before, commit)),
                             over_previous=request(before, commit)[0], over_two_back=request(two_back, commit)[0],
                             over_published=request(published, commit)[0],
                             entries=group.get("entries", [])))
            before = commit
    for row, ops in zip(rows, served_by_release(groups, head, plan.get("unowned", {}))):
        row["ops"] = ops
    rest = changed(before, head)
    over = [row["group"] for row in rows if max(row["over_previous"], row["over_two_back"]) >= TARGET]
    for row in rows:
        print(f"{row['group']:15} {row['over_previous'] / 2**20:6.2f} MiB over the previous release, "
              f"{row['over_two_back'] / 2**20:6.2f} MiB over the one before it, "
              f"{row['over_published'] / 2**20:6.2f} MiB over {published[:12]}, {row['files']} files, "
              f"commit {row['commit'][:12]}")
        if row["entries"]:
            print(f"    entry points in Rust from here: {' '.join(row['entries'])}")
        ops = row["ops"]
        if ops["served"]:
            print(f"    {len(ops['served'])} operations served in Rust from here: {' '.join(ops['served'])}")
        for kind, words in (("python", "owned, but always Python's"), ("restricted", "owned, for restricted callers only, so Python's")):
            if ops[kind]:
                print(f"    {words}: {' '.join(ops[kind])}")
    if rest:
        print(f"What the last release leaves out of {head[:12]}: {len(rest)} files, main's own changes since {published[:12]}")
    # The published program applies a release with `git apply --whitespace=error` (engine/offline.py), and refuses
    # a trailing space, a space before a tab or a blank line at the end of a file. So does this, for every release.
    spaces = []
    for base, row in zip([published] + [r["commit"] for r in rows], rows):
        done = subprocess.run(["git", "-C", str(ROOT), "-c", "core.whitespace=", "diff", "--check", base, row["commit"]],
                              capture_output=True, text=True)
        if done.returncode:
            spaces.append(f"{row['group']}:\n{done.stdout.strip()}")
    if spaces:
        raise SystemExit("Landing: the published program would refuse these whitespace errors:\n" + "\n".join(spaces))
    if "--json" in options:
        Path(options["--json"]).write_text(json.dumps(rows, indent=1) + "\n")
    blocks = generated(rows, head, published, merged)
    if "--plan" in options:
        path = ROOT / PLAN
        path.write_text(plan_text(path.read_text(), blocks))
        print(f"Wrote the table and the operation lists of {PLAN}")
    else:
        text = git("cat-file", "blob", f"{head}:{PLAN}").decode()
        if plan_text(text, blocks, table=False) != text:
            raise SystemExit(f"Landing: the operation lists of {PLAN} at {head[:12]} are not what it serves: "
                             "run with --plan")
    if "--take-in" in options:
        for base, row in zip([published] + [r["commit"] for r in rows], rows):
            with tempfile.TemporaryDirectory() as folder:
                take_in(options["--take-in"], base, row["commit"], Path(folder))
            print(f"The published program took in {row['group']}", flush=True)
    if over:
        raise SystemExit(f"Landing: over {TARGET / 2**20:.0f} MiB: {over}")
    return rows


if __name__ == "__main__":
    main(sys.argv[1:])
