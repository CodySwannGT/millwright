"""Read immutable local Git objects without a checkout, project hooks or dependency installation."""

import json
import os
from pathlib import Path
import re
import subprocess

from core import require
import quality_assets

PRIVATE = re.compile(
    r"(^|/)(?:\.env(?:\..*)?|\.npmrc|\.netrc|credentials(?:\..*)?|.*\.(?:key|pem|p12))$", re.I
)


def snapshot(root, ref="HEAD", *, filenames=None, preserved=None, path_limits=None):
    root = Path(root).resolve(strict=True)
    require(root.is_dir() and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]*", ref), "invalid_source")
    env = dict(
        PATH=os.environ["PATH"],
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_TERMINAL_PROMPT="0",
        LC_ALL="C",
    )

    def read(*args, data=None):
        r = subprocess.run(
            [
                "git",
                "--no-replace-objects",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-C",
                root,
                *args,
            ],
            env=env,
            input=data,
            timeout=90,
            capture_output=True,
        )
        require(not r.returncode, "quality_source_unavailable", args[0])
        return r.stdout

    require(read("rev-parse", "--show-prefix") == b"\n", "repository_root_required")
    rev = read("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip().decode()
    entries = []
    skipped = []
    total = 0
    count = 0
    missing = set(preserved or {})
    for row in read("ls-tree", "-rlz", rev).split(b"\0")[:-1]:
        attrs, path = row.split(b"\t", 1)
        mode, typ, oid, size = attrs.split()
        try:
            path = path.decode()
        except UnicodeDecodeError:
            # Git paths are bytes. Keep the original identity outside the text
            # namespace, even when a real filename contains U+FFFD.
            count += 1
            require(count <= 100000, "quality_source_budget")
            skipped.append(dict(path=None, path_hex=path.hex(), reason="non-UTF-8 path"))
            continue
        if path in missing:
            quality_assets.pinned(mode, typ, oid, preserved[path])
            skipped.append(dict(path=path, reason="preserved in Git only"))
            missing.remove(path)
            continue
        if mode not in (b"100644", b"100755") or PRIVATE.search(path):
            skipped.append(dict(path=path, reason="private path or link"))
            continue
        total += int(size)
        count += 1
        require(total <= 512 * 1024**2 and count <= 100000, "quality_source_budget")
        if path_limits is not None and (path not in path_limits or int(size) > path_limits[path]):
            # The caller checks the tree for omitted targets.
            continue
        if filenames is not None and path.rsplit("/", 1)[-1] not in filenames:
            continue
        entries.append((path, oid, int(size)))
    require(not missing, "preserved_asset_changed")
    # cat-file uses literal object IDs. No smudge filters, symlink traversal or archive attributes.
    buf = read("cat-file", "--batch", data=b"".join(oid + b"\n" for _, oid, _ in entries))
    offset = 0
    files = {}
    for path, oid, size in entries:
        header = oid + b" blob " + str(size).encode() + b"\n"
        require(buf.startswith(header, offset), "quality_object_error")
        offset += len(header)
        body = buf[offset : offset + size]
        offset += size + 1
        if b"\0" not in body:
            files[path] = body
    require(offset == len(buf), "quality_object_error")
    return rev, files, skipped


def design_sources(files):
    """Return leads for the agent. Presence alone never enables a requirement."""
    signals = {}
    for path, body in files.items():
        if re.search(
            r"(?i)(^|/)(\.storybook/|design[-_]?system/|design[-_]?tokens?/|tokens\.|.*\.stories\.)", path
        ):
            signals[path] = "design or component example"
        elif path.endswith("package.json"):
            try:
                pkg = json.loads(body)
                deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
                libs = sorted(
                    d for d in deps if re.search(r"storybook|@mui/|@chakra-ui/|@radix-ui/|design-system", d)
                )
                if libs:
                    signals[path] = libs
            except (ValueError, AttributeError, TypeError):
                pass
    return signals


def agent_sources(files):
    """Untrusted discovery hints. Never import a tool or follow an inherited instruction."""
    leads = {}
    for path in files:
        name = Path(path).name.lower()
        if name == "skill.md":
            leads[path] = "skill"
        elif re.search(r"(^|[._-])mcp([._-]|$)", name) or "/mcp/" in path.lower():
            leads[path] = "mcp"
        elif re.search(r"^(?:openapi|swagger|asyncapi)(?:[._-].*)?$|\.(?:graphqls?|proto)$", name):
            leads[path] = "api"
    return leads


def inspect(root, ref="HEAD", *, preserved=None):
    return inspect_snapshot(*snapshot(root, ref, preserved=preserved))


def inspect_snapshot(rev, files, skipped):
    import guidance
    from quality_inventory import inventory

    return dict(
        inventory(files),
        revision=rev,
        skipped=skipped,
        scanned=len(files),
        design_sources=design_sources(files),
        agent_sources=agent_sources(files),
        guidance=guidance.inspect(files),
    )
