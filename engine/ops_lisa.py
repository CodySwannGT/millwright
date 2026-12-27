"""Lisa discovery, conservative file ownership and single-writer transfer."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from core import Error, canonical, digest, now, require
from ops_controls import Authority, initial, supported, swap
from delivery_checks import RUNTIME, tar
from ops import write
from ops_lisa_versions import GATE_CONFIG, GATE_HOLD, LEVELS, installation
from quality_inventory import inventory

T = Path(__file__).resolve().parents[1] / "examples/lisa/templates"
TEMPLATES = {
    ".husky/pre-push": ("husky", b"#!/bin/sh\nset -eu\nsh .husky/pre-push.local\n"),
    "lefthook.yml": ("lefthook", b"extends:\n  - lefthook-local.yml\n"),
    "package.json": ("install", b'{"name":"portal","scripts":{},"devDependencies":{}}\n'),
    ".github/workflows/lisa.yml": ("workflow", b""),
}
NODE = "node@sha256:5ec23b7c622b00547753bc6ffd78085dd868a68aeb41c8e0a1418f033e13d96d"
RUBY = "ruby@sha256:65680693964528b522a38d85ec5065538c7ab9e75268802aab9770f39ee56de0"


def git(p, *args, data=None, index=None, raw=False):
    env = dict(
        PATH=os.environ["PATH"],
        HOME="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Millwright",
        GIT_AUTHOR_EMAIL="migration@example.invalid",
        GIT_COMMITTER_NAME="Millwright",
        GIT_COMMITTER_EMAIL="migration@example.invalid",
    )
    if index:
        env.update(GIT_INDEX_FILE=str(index))
    r = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "-c",
            "core.pager=cat",
            "-c",
            "commit.gpgSign=false",
            "-C",
            p,
            *args,
        ],
        input=data,
        env=env,
        capture_output=True,
        timeout=20,
    )
    require(r.returncode == 0, "GIT_INSPECTION_FAILED", str(args[0]))
    return r.stdout if raw else r.stdout.decode().strip()


def read(p):
    if p.exists() and not p.is_symlink() and p.stat().st_size < 1024**2:
        try:
            return json.loads(p.read_bytes())
        except (ValueError, UnicodeError):
            pass
    return {}


def inputs(root, sources):
    """Only owner-named exports. Never walk the user's home or follow Git includes."""
    require(isinstance(sources, dict) and set(sources) <= {"global_git", "plugins", "receipt", "templates"},
            "INVALID_SOURCES")
    templates = sources.get("templates", {})
    require(isinstance(templates, dict) and templates.keys() <= TEMPLATES.keys(), "INVALID_TEMPLATE")
    files = {k: v for k, v in sources.items() if k != "templates"}
    files.update(templates)
    hashes = {}
    for name, value in files.items():
        path = Path(value)
        require(path.is_absolute() and path.resolve() == path and not path.is_relative_to(root)
                and path.is_file() and path.stat().st_size < 1024**2, "INVALID_SOURCE", name)
        hashes[name] = digest(path.read_bytes())
    return hashes


def registrations(path, unknown):
    data = read(path)
    if isinstance(data, dict) and data and data.keys() <= {"scoped", "shared"}:
        if all(isinstance(v, list) and all(isinstance(x, str) and
               re.fullmatch(r"[@A-Za-z0-9./_+-]{1,120}", x) for x in v) for v in data.values()):
            if data.get("scoped"):
                unknown.append("active project plugin registration")
            return data
    unknown.append("unresolved plugin registrations")
    return {}


def compatible(rel, template, data):
    # A historical file requires both independent byte identity and understood
    # behavior. Only annotation drift of the shipped shell and YAML wrappers.
    if rel not in (".husky/pre-push", "lefthook.yml"):
        return False
    def body(b):
        return [line for line in b.split(b"\n") if not line.startswith(b"# ")]
    return body(template) == body(data)


def literal_calls(rel, data, unknown):
    """Follow simple local shell aliases. Hold dynamic commands instead of evaluating them."""
    variables = {}
    shell = (rel.startswith(".husky/") or rel.endswith(".sh") or rel == "checks/push"
             or data.startswith((b"#!/bin/sh", b"#!/usr/bin/env bash")))
    for n, line in enumerate(data.decode(errors="replace").splitlines(), 1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if shell:
            assign = re.fullmatch(r"""(\w+)=["']?([a-zA-Z0-9_./-]+)["']?""", text)
            if assign:
                variables[assign[1]] = assign[2]
                continue
            text = re.sub(r"\$\{?(\w+)\}?", lambda m: variables.get(m[1], m[0]), text)
            if re.search(r"\$[a-zA-Z_{(]|`|\beval\b", text):
                unknown.append(f"dynamic caller:{rel}:{n}")
        yield n, text


class ProjectInputs(Mapping):
    """Keep hashes for the whole checkout. Load only requested inputs, bound to the first scan."""

    def __init__(self, root, files):
        self.root, self.files = root, files

    def __iter__(self):
        return iter(self.files)

    def __len__(self):
        return len(self.files)

    def __contains__(self, key):
        return key in self.files

    def __getitem__(self, key):
        expected = self.files[key]["sha256"]
        path = self.root / key
        require(path.resolve() == path and path.is_file(), "PLAN_DRIFT", key)
        data = path.read_bytes()
        require(digest(data) == expected, "PLAN_DRIFT", key)
        return data


def lisa_call(ref):
    return bool(re.search(r"/lisa(?:/|@)", ref, re.IGNORECASE))


def guidance_lines(rel, snapshot):
    """Auto-loaded agent instructions can reactivate Lisa without a shell or workflow call."""
    # Tools also register agents, plugins and servers by path. Scan their project
    # directories even when the top-level instructions have already been retired.
    if Path(rel).name.lower() not in {
        "agents.md", "agents.override.md", "claude.md", "claude.local.md",
        "gemini.md", "copilot-instructions.md", ".cursorrules", "skill.md",
        "opencode.json", "opencode.jsonc", ".mcp.json", ".claude.json",
    } and not re.search(r"(?:^|/)(?:\.(?:agents|claude|codex|cursor|gemini|opencode)|"
                        r"\.github/(?:agents|instructions|prompts|skills|hooks))/", rel, re.I):
        return []
    # Report only locations. Mixed guidance is project property, including the parts
    # between generated delimiters. A marker is never permission to strip a block.
    # A server entry can carry only the _lisaManaged flag, with no package name.
    token = re.compile(rb"(?<![A-Za-z0-9])lisa(?:Managed)?(?![A-Za-z0-9])", re.I)
    count, lines = 0, []
    for i, line in enumerate(snapshot[rel].splitlines(), 1):
        if token.search(line):
            count += 1
            if len(lines) < 32:
                lines.append(i)
    if count or token.search(rel.encode()):
        return dict(count=count, lines=lines)


def observe(p, control, sources=None, *, transferring=()):
    require((p / ".git").exists(), "NOT_GIT_ROOT")
    common = Path(git(p, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    head = git(p, "rev-parse", "HEAD")
    index = git(p, "ls-files", "-s", "-z")
    tracked = {s.split("\t", 1)[1]: s.split()[1] for s in index.split("\0") if "\t" in s}
    sources = sources or {}
    unknown = []
    source_hashes = inputs(p, sources)
    plugins = {}
    if "plugins" in sources:
        plugins["global"] = registrations(Path(sources["plugins"]), unknown)
    config = git(p, "config", "--local", "--no-includes", "--list")
    if "global_git" in sources:
        inherited = git(p, "config", "--file", sources["global_git"], "--no-includes", "--list")
        config = inherited + "\n" + config
    dangerous = re.search("(?im)^(filter\\.|include|core\\.sshcommand|diff\\.|merge\\.)", config)
    hooks = next(
        (s.split("=", 1)[1] for s in reversed(config.splitlines()) if s.startswith("core.hookspath=")), ".git/hooks"
    )
    files = {}
    templates = {k: "missing" for k in sources.get("templates", {})}
    snapshot = ProjectInputs(p, files)
    if dangerous:
        unknown.append("inherited configuration")
    calls = {}
    workflows = {}
    guidance = {}
    records = []
    for root, dirs, names in os.walk(p):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "vendor", ".bundle")]
        unknown.extend("linked directory:" + str((Path(root) / d).relative_to(p))
                       for d in dirs if (Path(root) / d).is_symlink())
        for name in names:
            f = Path(root) / name
            rel = str(f.relative_to(p))
            if rel == ".git":
                continue
            if f.is_symlink() or not f.is_file():
                unknown.append(rel)
                continue
            if rel in TEMPLATES or "workflow" in rel:
                data = f.read_bytes()
                d = digest(data)
            else:
                with f.open("rb") as stream:
                    d = hashlib.file_digest(stream, "sha256").hexdigest()
            cls = "project"
            if rel in TEMPLATES:
                template = (T / TEMPLATES[rel][0]).read_bytes()
                cls = "managed" if template == data else "modified"
                if rel in templates:
                    matched = source_hashes[rel] == d
                    templates[rel] = "exact" if matched else "different"
                    if not matched:
                        cls = "modified"
                        if rel not in transferring or data != TEMPLATES[rel][1]:
                            unknown.append("template mismatch:" + rel)
                    elif template == data or compatible(rel, template, data):
                        cls = "managed"
                    else:
                        cls = "unknown"
                        unknown.append("unsupported template:" + rel)
                if cls == "managed" and (
                    rel not in tracked
                    or tracked[rel] != git(p, "hash-object", "--no-filters", rel)
                    or git(p, "ls-tree", "HEAD", "--", rel).split()[2:3] != [tracked[rel]]
                ):
                    unknown.append("dirty:" + rel)
                if cls == "modified" and b"lisa" in data.lower():
                    unknown.append("edited:" + rel)
            elif "lisa" in rel.lower():
                cls = "unknown"
            if rel.endswith(".local") or "-local." in rel:
                cls = "overlay"
            if any(
                x in rel
                for x in (
                    "hook",
                    "husky",
                    "workflow",
                    "package.json",
                    "settings",
                    "plugin",
                    "schedule",
                    "checks/",
                )
            ):
                calls[rel] = []
                if "workflow" in rel:
                    workflows[rel] = re.findall(
                        r"""(?m)^\s*(?:-\s*)?uses:\s*['"]?([\w./-]+@[\w./-]+)['"]?(?=\s|$)""",
                        data.decode(errors="replace"),
                    )
                    for ref in workflows[rel]:
                        if lisa_call(ref) and not re.fullmatch(r"[a-fA-F0-9]{40}", ref.split("@")[-1]):
                            unknown.append("mutable Lisa workflow:" + rel)
            files[rel] = dict(
                sha256=d,
                ownership=cls,
                tracked=rel in tracked,
                mode=f.stat().st_mode & 0o777,
                action="replace" if cls == "managed" else "retain",
                replacement=digest(TEMPLATES[rel][1]) if cls == "managed" else None,
                inverse=d if cls == "managed" else None,
            )
            if evidence := guidance_lines(rel, snapshot):
                guidance[rel] = evidence
                unknown.append("Lisa guidance:" + rel)
    for path, match in templates.items():
        if match == "missing" and (path not in transferring or TEMPLATES[path][1]):
            unknown.append("missing template:" + path)
    # Trace local filenames in execution order across nested scripts. Only report
    # identifiers and line numbers, never arbitrary command text or environment values.
    edges = []
    pending = list(calls)
    for rel in pending:
        data = snapshot[rel]
        if (files[rel]["ownership"] != "managed" and rel != ".lisa/plugins.json"
                and re.search(rb"(?i)\blisa\b", data)):
            unknown.append("caller:" + rel)
        for n, line in literal_calls(rel, data, unknown):
            for token in re.findall(r"[a-zA-Z0-9_./-]+", line):
                name = token.removeprefix("./")
                local = (Path(rel).parent / name).as_posix()
                target = next((k for k in (name,local) if k in files and k != rel), None)
                if target:
                    calls[rel].append(target)
                    edges.append(dict(source=rel, target=target, line=n))
                    if target not in calls:
                        calls[target] = []
                        pending.append(target)
                elif name in ("lisa", "postinstall", "global-lisa", "push"):
                    calls[rel].append(name)
    controls = {}
    try:
        if control:
            controls = control.read()
    except Error as e:
        unknown.append(e.code)
    if not initial(controls):
        unknown.append("unverifiable writer")
        if not supported(controls):
            controls = {}
    if any(controls.get(k) for k in ("leases","callbacks","pending_releases")):
        unknown.append("undrained external effects")
    if git(p, "remote") and (not control or control.local):
        unknown.append("remote protections require provider fencing")
    if not (control and not control.local) and controls.get("routes"):
        unknown.append("unverified external routes")
    effective = Path(hooks) if hooks != ".git/hooks" else common / "hooks"
    effective = effective if effective.is_absolute() else p / effective
    if not effective.resolve().is_relative_to(p) and effective != common / "hooks":
        unknown.append("external hooks path")
    hook_files = {}
    if effective.is_dir() and not effective.is_symlink() and (
        effective == common / "hooks" or effective.resolve().is_relative_to(p)
    ):
        for f in sorted(effective.iterdir()):
            if f.name.endswith(".sample"):
                continue
            if f.is_symlink() or not f.is_file():
                unknown.append("unresolved hook:" + f.name)
                continue
            hook_files[f.name] = dict(sha256=digest(f.read_bytes()), executable=os.access(f, os.X_OK))
            if effective == common / "hooks" and os.access(f, os.X_OK):
                unknown.append("unmanaged git hook:" + f.name)
    if effective.is_symlink():
        unknown.append("linked hooks directory")
    if ".lisa/plugins.json" in files:
        plugins["local"] = registrations(p / ".lisa/plugins.json", unknown)
    versions = installation(p, snapshot, sources, unknown)
    if not any(k in files for k in (".husky/pre-push", "lefthook.yml")):
        unknown.append("no supported layer")
    history = read(p / ".lisa/records.json") if ".lisa/records.json" in files else []
    if not isinstance(history, list):
        unknown.append("unreadable history")
        history = []
    for r in history:
        if isinstance(r, dict):
            records.append(dict({k:r[k] for k in ("id","state","channel","links","date","type") if k in r},
                                source=".lisa/records.json", position=len(records), sha256=digest(r)))

    if any(f in files for f in (".npmrc", "binding.gyp", "npm-shrinkwrap.json")):
        unknown.append("unresolved install configuration")
    return dict(
        root=str(p),
        sources=sources,
        source_hashes=source_hashes,
        templates=templates,
        plugins=plugins,
        shared_owner=digest(str(common)),
        common=str(common),
        head=head,
        files=files,
        quality=inventory(snapshot),
        index=digest(index),
        hooks=hooks,
        hook_files=hook_files,
        edges=edges,
        **versions,
        config=digest(config),
        calls=calls,
        workflows=workflows,
        **({"lisa_guidance": guidance} if guidance else {}),
        records=records,
        worktrees=git(p, "worktree", "list", "--porcelain").splitlines(),
        stashes=git(p, "stash", "list", "--format=%H").splitlines(),
        branches=git(p, "branch", "--format=%(refname) %(objectname)").splitlines(),
        control=control.spec if control else None,
        controls=controls,
        unknown=sorted(set(unknown)),
    )


def compare(files):
    rails = "lefthook.yml" in files
    if rails:
        image = RUBY
        require(
            b"lefthook-local.yml" in files["lefthook.yml"][1]
            and b"run: sh checks/push" in files["lefthook-local.yml"][1],
            "UNWIRED",
        )
        command = "sh checks/push"
        failures = [
            ("app.rb", "TEST_PRIVATE=1", "leaked-test-token"),
            ("db/schema.rb", "", "bad-schema"),
            ("app.rb", "def active; false; end", "wrong-state"),
        ]
    else:
        image = NODE
        command = "sh .husky/pre-push"
        failures = [
            ("dist/main.js", "", "missing-asset"),
            ("boot.ts", 'throw Error("boot-failed")', "boot-failed"),
        ]
    result = []
    for key, value, reason in [(None, None, None), *failures]:
        changed = files.copy()
        if key:
            changed[key] = (0o644, value.encode())
        start = time.monotonic()
        r = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                *RUNTIME,
                image,
                "sh",
                "-ec",
                "cd /tmp && tar xf - && " + command,
            ],
            input=tar(changed),
            capture_output=True,
            timeout=45,
        )
        require(
            (not reason and r.returncode == 0)
            or (reason and r.returncode not in (0, 125, 126, 127) and reason.encode() in r.stdout + r.stderr),
            "CONTROL_LOST",
            str(key),
        )
        result.append(
            dict(
                case=key or "good",
                expected=reason,
                status=r.returncode,
                elapsed=round(time.monotonic() - start, 4),
                output=digest(r.stdout + r.stderr),
            )
        )
    return dict(image=image, command=command, cases=result, external_jobs=0)


def clean_install(p, commit):
    # Extract the installation inputs directly from the new commit, never from
    # a developer's worktree, npm configuration or node_modules.
    files = {}
    for path in ("package.json", "package-lock.json", "lisa-install.js"):
        if git(p, "ls-tree", commit, "--", path):
            files[path] = (0o644, git(p, "show", commit + ":" + path, raw=True))
    require(not json.loads(files["package.json"][1])["scripts"], "REACTIVATION_RISK")
    data = tar(files)
    r = subprocess.run(
        ["docker", "run", "--rm", "-i", *RUNTIME, NODE, "sh", "-ec",
         "cd /tmp; mkdir project; cd project; tar xf -; "
         "npm install --offline --no-audit --no-fund; test ! -e node_modules/lisa"],
        input=data, capture_output=True, timeout=45,
    )
    require(r.returncode == 0, "REINSTALL_FAILED")
    return dict(commit=commit, image=NODE, inputs=digest(data), status=r.returncode,
                output=digest(r.stdout + r.stderr))


def prepare(c, m):
    p = Path(m["root"])
    require(observe(p, Authority(c, m["control"]), m["observed"].get("sources")) == m["observed"], "PLAN_DRIFT")
    prior = m["observed"]["head"]
    selected = {
        k: (p / k).read_bytes() for k, v in m["observed"]["files"].items() if v["action"] == "replace"
    }
    require(
        "package.json" in selected and (".husky/pre-push" in selected or "lefthook.yml" in selected),
        "OWNERSHIP_UNKNOWN",
    )
    # Replay real local controls with only allowed inputs and no egress.
    files = {
        k: (v["mode"], (p / k).read_bytes())
        for k, v in m["observed"]["files"].items()
        if k.startswith(("checks/", "db/", ".husky/", "dist/"))
        or k in ("app.rb", "test.rb", "lefthook-local.yml", "lefthook.yml", "boot.ts", "package.json")
    }
    for k in files:
        require(
            git(p, "hash-object", "--no-filters", k) == git(p, "rev-parse", "HEAD:" + k),
            "UNCOMMITTED_CONTROL",
            k,
        )
    before = compare(files)
    after = {**files, **{k: (files[k][0], TEMPLATES[k][1]) for k in selected if k in files}}
    target = compare(after)
    root = c.home / "migrations"
    root.mkdir(exist_ok=True)
    identity = c.home / "keys" / "migration.age"
    if not identity.exists():
        subprocess.run(["age-keygen", "-o", identity], check=True, capture_output=True)
    recipient = subprocess.check_output(["age-keygen", "-y", identity]).decode().strip()
    snapshot = canonical(
        dict(files={k: v.decode() for k, v in selected.items()}, controls=m["observed"]["controls"])
    ).encode()
    sealed = subprocess.check_output(["age", "-r", recipient], input=snapshot)
    write(root / m["id"], sealed)
    require(
        subprocess.check_output(["age", "-d", "-i", identity], input=sealed) == snapshot, "REHEARSAL_FAILED"
    )
    with tempfile.TemporaryDirectory() as tmp:
        idx = Path(tmp) / "index"
        git(p, "read-tree", prior, index=idx)
        for k in selected:
            value = TEMPLATES[k][1]
            if value:
                oid = git(p, "hash-object", "-w", "--stdin", data=value)
                mode = "100755" if files[k][0] & 0o111 else "100644"
                git(p, "update-index", "--add", "--cacheinfo", mode, oid, k, index=idx)
            else:
                git(p, "update-index", "--force-remove", "--", k, index=idx)
        tree = git(p, "write-tree", index=idx)
        commit = git(p, "commit-tree", tree, "-p", prior, "-m", m["ticket"] + " transfer project checks")
    return dict(
        m,
        shadow=dict(source=before, replacement=target, reinstall=clean_install(p, commit)),
        commit=commit,
        controls={k: digest(v) for k, (_, v) in files.items() if k not in selected},
        changes=list(selected),
        phase="prepared",
        snapshot=digest(sealed),
    )


def preserve_quality(m, p, control, *, rollback=False):
    """Recheck all declarations and opaque files, including untracked overlays."""
    for k, h in m["controls"].items():
        src = p / k
        require(
            src.resolve().is_relative_to(p) and src.is_file() and digest(src.read_bytes()) == h,
            "CONTROL_DRIFT",
            k,
        )
    original = m["observed"].get("quality")
    require(original is not None, "REPLAN_QUALITY")
    # Only exact known wrappers may change. Their replacements are separately
    # compared on passing and failing controls. Every other byte stays pinned.
    changed = set(m["changes"])
    require(changed <= TEMPLATES.keys(), "UNOWNED_QUALITY_CHANGE")
    # A transferred wrapper may now match the reviewed replacement instead of its historical source.
    scan = observe(p, control, m["observed"].get("sources"), transferring=changed)
    require(scan["source_hashes"] == m["observed"].get("source_hashes", {}), "SOURCE_DRIFT")
    original_scan = m["observed"]
    # Older in-flight transfers recorded only the installed version and receipts.
    keys = ("installed", "receipts", "installed_files", "apply_receipts")
    for key in keys:
        if key in original_scan:
            require(scan[key] == original_scan[key], "VERSION_DRIFT")
    for path in ("package-lock.json", "bun.lock", ".lisa/apply-receipt.json", ".lisa/receipt.json"):
        require(scan["files"].get(path) == m["observed"]["files"].get(path), "VERSION_DRIFT")
    require(scan["config"] == m["observed"]["config"] and scan["hooks"] == m["observed"]["hooks"],
            "HOOK_CONFIG_DRIFT")
    tolerated = {"unverifiable writer"}
    # A plan issued by an older controller must still be reversible. Only an
    # unchanged, previously pinned configuration can qualify for rollback.
    if rollback and GATE_CONFIG in original["files"] and (
        scan["files"].get(GATE_CONFIG) == original_scan["files"].get(GATE_CONFIG)
    ):
        tolerated.add(GATE_HOLD)
    if rollback:
        # A pre-upgrade plan may not have recognized these instructions. Permit the
        # original bytes only when returning control to the previous writer.
        for name in scan.get("lisa_guidance", {}):
            if scan["files"][name] == original_scan["files"].get(name):
                tolerated.add("Lisa guidance:" + name)
    require(set(scan["unknown"]) <= tolerated, "CONTROL_DRIFT")

    wrappers = {p / name for name in changed}

    def retained_hooks(observation):
        return {name: row for name, row in observation["hook_files"].items()
                if p / observation["hooks"] / name not in wrappers}

    require(retained_hooks(scan) == retained_hooks(original_scan), "CONTROL_DRIFT")
    current = scan["quality"]
    retained = {path: h for path, h in original["files"].items() if path not in changed}
    actual = {path: h for path, h in current["files"].items() if path not in changed}
    require(retained == actual, "QUALITY_DRIFT", "replan changed quality declarations or overrides")
    return dict(
        retained=retained,
        wrappers=sorted(changed),
        rules=sum(row["path"] in retained for row in original["rules"]),
        before=digest(original),
        after=digest(current),
        gaps=len(current["gaps"]),
    )


def readback(m, p, rollback):
    goal = m["observed"]["head"] if rollback else m["commit"]
    require(git(p, "rev-parse", "HEAD") == goal, "HEAD_MOVED")
    for k in m["changes"]:
        path = p / k
        info = git(p, "ls-tree", goal, "--", k).split()
        staged = git(p, "ls-files", "-s", "--", k).split()
        require(not path.is_symlink() and path.resolve().is_relative_to(p), "CONCURRENT_EDIT", k)
        if info:
            require(path.is_file() and git(p, "hash-object", "--no-filters", k) == info[2]
                    and bool(path.stat().st_mode & 0o111) == (info[0] == "100755"), "CONCURRENT_EDIT", k)
            require(staged[:2] == [info[0], info[2]], "CONCURRENT_INDEX", k)
        else:
            require(not path.exists() and not staged, "CONCURRENT_EDIT", k)


def mirror_state(c, m):
    """The application checkout and the bare repository used by workers are separate copies."""
    import knowledge

    project = c.need("project", m["project"])
    mirror = c.home / "repos" / project["id"] / "app.git"
    require(project["repos"] == {"app": m["root"]} and project["mirrors"] == {"app": str(mirror)}
            and mirror.resolve() == mirror and not project["managed"], "MIGRATION_PROJECT")
    ref = "refs/heads/" + project["branch"]
    require(git(Path(m["root"]), "symbolic-ref", "HEAD") == ref, "MIGRATION_BRANCH")
    head = knowledge.git(mirror, "rev-parse", ref)
    require(head in (m["observed"]["head"], m["commit"]), "MIRROR_DRIFT")
    require(not any(x["state"] == "active" and c.need("ticket", x["ticket"])["project"] == project["id"]
                    for x in c.all("attempt")), "DRAIN_WRITERS")
    return project, mirror, ref, head


def align(c, m, rollback):
    """Resume after either ref moved. Never reset unrelated work or fetch a moving branch."""
    import knowledge

    project, mirror, ref, current = mirror_state(c, m)
    goal = m["observed"]["head"] if rollback else m["commit"]
    view = knowledge.inspect(m["root"], project["branch"])
    require(view["head"] == goal, "HEAD_MOVED")
    if current != goal:
        if not rollback:
            knowledge.git(mirror, "fetch", "--no-tags", "--no-write-fetch-head",
                          "--no-recurse-submodules", "--", m["root"], goal)
        knowledge.git(mirror, "update-ref", ref, goal, current)
    inventory = dict(app=view)
    if project["inventory"] != inventory or project.get("migration") != m["id"]:
        project = c.put("project", project["id"], dict(project, inventory=inventory, migration=m["id"]),
                        project["rev"])
        knowledge.curate(c, "project", project)
    if c.get("index", project["id"], {}).get("sources") != {"app": goal}:
        knowledge.index(c, project)
    require(c.need("index", project["id"])["sources"] == {"app": goal}
            and knowledge.git(mirror, "rev-parse", ref) == goal, "MIRROR_DRIFT")
    readback(m, Path(m["root"]), rollback)
    return goal


def source_ready(c, project):
    """A rollback returns writer ownership to Lisa. Never offer that source to a new worker."""
    import knowledge

    plan = project.get("migration")
    if not plan:
        # Older handoffs predate the project backlink. Do not infer authority from the project ID.
        plans = [row for row in c.all("migration") if row.get("project") == project["id"]]
        if not plans:
            return True
        if len(plans) != 1:
            return False
        plan = plans[0]["id"]
    m = c.get("migration", plan, {})
    if (m.get("project") != project["id"] or m.get("phase") != "active"
            or not m.get("worker_source") or m["worker_source"] != m.get("commit")):
        return False
    try:
        return knowledge.git(project["mirrors"]["app"], "merge-base", m["commit"],
                             "refs/heads/" + project["branch"]) == m["commit"]
    except Error:
        return False


def transfer(c, m, rollback, control, ctrl, nextstate):
    p = Path(m["root"])
    observed = m["observed"]
    old = observed["head"]
    new = m["commit"]
    base, goal = (new, old) if rollback else (old, new)
    require(ctrl.get("writer") == "none" and ctrl["plan"] == m["id"], "FENCE_REQUIRED")
    require(git(p, "rev-parse", "HEAD") in (base, goal), "HEAD_MOVED")
    preserve_quality(m, p, control, rollback=rollback)
    sealed = (c.home / "migrations" / m["id"]).read_bytes()
    require(m["snapshot"] == digest(sealed), "SNAPSHOT_CHANGED")
    snapshot = json.loads(
        subprocess.check_output(["age", "-d", "-i", c.home / "keys" / "migration.age"], input=sealed)
    )
    changes = []
    for k in m["changes"]:
        idx = git(p, "ls-files", "-s", "--", k).split()
        state = idx[1] if idx else None
        allowed = []
        for commit in (old, new):
            info = git(p, "ls-tree", commit, "--", k).split()
            allowed.append(info[2] if info else None)
        require(state in allowed, "CONCURRENT_INDEX", k)
        path = p / k
        a = snapshot["files"][k].encode()
        b = TEMPLATES[k][1]
        require(
            path.resolve().is_relative_to(p)
            and not path.is_symlink()
            and (path.read_bytes() if path.exists() else None) in (a, b or None),
            "CONCURRENT_EDIT",
            k,
        )
        data = a if rollback else b
        changes.append((path, data, k, a, b))
    # Check every wrapper before touching any of them.
    require(control.read() == ctrl, "WRITER_DRIFT")
    for path, data, k, a, b in changes:
        require(not path.is_symlink() and path.resolve().is_relative_to(p)
                and (path.read_bytes() if path.exists() else None) in (a, b or None), "CONCURRENT_EDIT", k)
        if data:
            write(path, data)
            path.chmod(observed["files"][k]["mode"])
        else:
            path.unlink(missing_ok=True)
    if git(p, "rev-parse", "HEAD") == base:
        git(p, "update-ref", "HEAD", goal, base)
    git(p, "reset", "-q", goal, "--", *m["changes"])
    readback(m, p, rollback)
    if not rollback:
        require(
            "postinstall" not in json.loads(git(p, "show", "HEAD:package.json"))["scripts"],
            "REACTIVATION_RISK",
        )
    preservation = preserve_quality(m, p, control, rollback=rollback)
    source = align(c, m, rollback)
    control.change(ctrl, nextstate)
    return dict(
        m,
        phase="rolled_back" if rollback else "active",
        generation=nextstate["generation"],
        worker_source=source,
        quality_preservation=preservation,
    )


def summary(plan):
    """Return a compact view of the same plan. Keep the detailed evidence addressable by ID."""
    obs = plan["observed"]
    holds = Counter(reason.rsplit(":", 1)[0] if reason.startswith("dynamic caller:") else reason
                    for reason in obs["unknown"])
    workflows = {}
    for path, calls in obs["workflows"].items():
        for ref in calls:
            if lisa_call(ref):
                workflows.setdefault(path, []).append(ref)
    extra = dict(worker_source=plan.get("worker_source"), archived_records=len(obs["records"]))
    if "gates" in obs:
        gates = obs["gates"]
        counts = Counter(row["level"] for row in gates["declarations"])
        defaults = sum(row["level"] != "off" and not ({"run_sha256", "await_sha256"} & row.keys())
                       for row in gates["declarations"])
        extra["gates"] = dict({k: counts[k] for k in LEVELS}, registry_defaults=defaults,
                              unresolved=gates["unresolved"])
    return dict(id=plan["id"], root=plan["root"], phase=plan["phase"], head=obs["head"], **extra,
                holds=dict(holds), replacements=sorted(k for k, v in obs["files"].items() if v["action"] == "replace"),
                lisa_workflows=workflows, lisa_guidance=obs.get("lisa_guidance", {}),
                templates=obs.get("templates", {}),
                **{k: obs.get(k) for k in ("declared", "pinned", "installed", "receipt", "apply_receipts",
                                           "packages", "version_gaps", "lisa_scripts")})


def handle(c, op, a):
    if op == "migration.callback":
        m = c.need("migration", a["id"])
        s = Authority(c, m["control"]).read()
        require(supported(s) and s.get("plan") == m["id"] and m["phase"] in ("active","rolled_back")
                and s["generation"] == m["generation"], "STALE_CALLBACK")
        require(s["generation"] == a["generation"] and s["writer"] == a["source"] != "none", "STALE_CALLBACK")
        require(isinstance(a["key"], str) and 0 < len(a["key"]) <= 256, "INVALID_KEY")
        key = digest(["migration", m["observed"]["common"], a["key"]])
        return c.get("callback", key) or c.put("callback", key, dict(source=a["source"], plan=m["id"]))
    actions = [k for k in ("status", "apply", "resume", "rollback") if k in a]
    if a.get("summary"):
        require(not actions or actions == ["status"], "SUMMARY_READ_ONLY")
    if not actions:
        paths = a.get("paths", a.get("roots"))
        require(a.get("from") == "lisa" and paths, "MISSING_ROOTS")
        ownership = a.get("issue_ownership", "factory")
        require(ownership in ("factory", "shared"), "invalid_issue_ownership")
        result = []
        for path in paths:
            p = Path(path).resolve()
            control = a.get("controls", {}).get(str(p), a.get("controls", {}).get(path))
            if isinstance(control, dict):
                grant = c.need("grant", control["ref"])
                spec = dict(control, endpoint=digest(grant.get("url")))
            elif control:
                file = Path(control)
                require(not file.is_symlink() and not file.resolve().is_relative_to(p), "UNSAFE_CONTROL")
                spec = str(file.resolve())
            else:
                spec = None
            sources = a.get("sources", {}).get(str(p), a.get("sources", {}).get(path))
            observed = observe(p, Authority(c, spec) if spec else None, sources)
            if any(r["observed"]["common"] == observed["common"] for r in result):
                continue
            # Preserve IDs for existing factory-owned migration plans.
            mid = digest([c.instance, observed] if ownership == "factory" else [c.instance, observed, ownership])
            result.append(
                c.get("migration", mid)
                or c.put(
                    "migration",
                    mid,
                    dict(root=str(p), control=observed["control"], observed=observed, phase="planned",
                         issue_ownership=ownership),
                )
            )
        return [summary(row) for row in result] if a.get("summary") else result
    require(len(actions) == 1, "AMBIGUOUS_ACTION")
    action = actions[0]
    mid = a[action]
    m = c.need("migration", mid)
    ownership = m.get("issue_ownership", "factory")
    require(a.get("issue_ownership", ownership) == ownership, "ownership_mismatch")
    if a.get("summary"):
        return summary(m)
    if action == "status" or m["phase"] == "rolled_back" or (
            m["phase"] == "active" and action != "rollback" and (action != "resume" or m.get("worker_source"))):
        return m
    require(not m["observed"]["unknown"], "UNRESOLVED_CONTROLS")
    if m["phase"] == "planned":
        require(action == "apply", "APPLY_FIRST")
        project = "lisa-" + mid[:10]
        if not c.get("project", project):
            c.call("project.adopt", dict(id=project, repos={"app": m["root"]}, policy={}, issue_ownership=ownership))
        current = c.need("project", project)
        require(current["repos"] == {"app": m["root"]} and current.get("migration", mid) == mid,
                "MIGRATION_PROJECT")
        c.put("project", project, dict(current, migration=mid), current["rev"])
        for record in m["observed"]["records"]:
            key = digest([mid, record])
            c.put(
                "legacy",
                key,
                dict(
                    source=m["root"],
                    observed=now(),
                    project=project,
                    record=record,
                    visibility="private",
                    confidence="imported",
                    active=False,
                ),
            )
        ticket = "MIG-" + mid[:10]
        if not c.get("ticket", ticket):
            import work
            work.submit(
                c,
                dict(
                    id=ticket,
                    project=project,
                    title="Transfer Lisa writer",
                    scope=list(TEMPLATES),
                    acceptance=["Control parity and single writer"],
                    risk="high",
                    dependencies=[],
                    budget=dict(seconds=600, cash=0),
                    authorized=True,
                    source="migration",
                ),
                instrument="migration_readback",
            )
            t = c.need("ticket", ticket)
            require(t.get("instrument") == "migration_readback", "migration_ticket")
            c.put("ticket", ticket, dict(t, hold=True, state="planning", cause="managed by plan " + mid))
        else:
            require(c.need("ticket", ticket).get("cause") == "managed by plan " + mid, "migration_ticket")
        m = prepare(c, dict(m, ticket=ticket, project=project))
        c.put("migration", mid, m)
        c.commit()
    control = Authority(c, m["control"])
    with control.lock():
        return reconcile(c, m, control, action, a.get("stop_after_fence"))


def reconcile(c, m, control, action, stop):
    mid = m["id"]
    state = control.read()
    require(supported(state), "WRITER_DRIFT")
    require(not any(state[k] for k in ("leases", "callbacks", "pending_releases")), "DRAIN_WRITERS")
    reverse = action == "rollback" or m["phase"] == "reversing"
    original = m["observed"]["controls"]
    require(initial(original), "CONTROL_COLLISION")
    fence, active = swap(original, mid, "millwright")
    reverting, reverted = swap(active, mid, "lisa")
    # A reversal before activation goes from the forward fence straight back
    # to the original owner. Persist the intended generation before each effect.
    if reverse and (m.get("reverse_early") or (state == fence and m["phase"] in ("prepared","fenced"))):
        reverting, reverted = swap(original, mid, "lisa")
        m = dict(m, reverse_early=True)
    before, blocked, goal = (active, reverting, reverted) if reverse else (original, fence, active)
    require(state in (before, blocked, goal), "WRITER_DRIFT")
    mirror_state(c, m)
    if state == goal:
        # A prior write may have succeeded before the journal commit.
        p = Path(m["root"])
        readback(m, p, reverse)
        preserved = preserve_quality(m, p, control, rollback=reverse)
        result = dict(m, phase="rolled_back" if reverse else "active", generation=goal["generation"],
                      quality_preservation=preserved, worker_source=align(c, m, reverse))
    else:
        if state == before:
            # Refuse an obsolete transfer before suspending the current writer.
            preserve_quality(m, Path(m["root"]), control, rollback=reverse)
            if reverse and m["phase"] == "active":
                # An external fence can take effect even if its acknowledgement is lost.
                # Stop admitting workers and make the direction durable first.
                m = c.put("migration", mid, dict(m, phase="reversing"))
                c.commit()
                mirror_state(c, m)
            control.change(before, blocked)
        m = c.put("migration", mid, dict(m, phase="reversing" if reverse else "fenced"))
        c.commit()
        if stop:
            return m
        result = transfer(c, m, reverse, control, blocked, goal)
    t = c.need("ticket", m["ticket"])
    c.put(
        "ticket",
        m["ticket"],
        dict(
            t,
            hold=False,
            state="cancelled" if reverse else "completed",
            cause="migration " + result["phase"],
            instrument="migration_readback",
            evidence=[c.blob(canonical(m["shadow"]).encode()),
                      c.blob(canonical({k: result[k] for k in
                                        ("phase", "generation", "quality_preservation", "worker_source")}).encode())],
        ),
    )
    return c.put("migration", mid, result)
