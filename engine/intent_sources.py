"""Policy-selected observations. Read pinned Git objects only, never check out source."""
import os
import re
import subprocess
from pathlib import Path
from time import monotonic

from core import Error, digest, require
from guidance_facts import _parse as parse_json, _parts as pointer_parts
from quality_git import PRIVATE

MAX_FILE = 256 * 1024
MAX_TOTAL = 2 * 1024 * 1024
MAX_SECONDS = 10
MAX_INTEGER = (1 << 53) - 1
_INVALID = "invalid_intent_source"


def _text(value, limit):
    return type(value) is str and len(value) <= limit and value.isprintable()


def valid(kind, value):
    """Validate answers and observed values using identical scalar constraints."""
    if kind == "integer":
        return type(value) is int and -MAX_INTEGER <= value <= MAX_INTEGER
    if kind == "boolean":
        return type(value) is bool
    return kind == "string" and _text(value, 512) and bool(value.strip())


def _identifier(name):
    return (_text(name, 100) and ".." not in name
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name))


def _path(path):
    return (_text(path, 320) and "\\" not in path and ":" not in path
            and all(p.lower() not in ("", ".", "..", ".git") for p in path.split("/")))


def validate(field):
    require(type(field) is dict and set(field) <= {"type", "label", "sources"}
            and field.get("type") in ("integer", "boolean", "string")
            and _text(field.get("label"), 512) and field["label"].strip(), _INVALID)
    sources = field.get("sources", [])
    require(type(sources) is list and len(sources) <= 16, _INVALID)
    for source in sources:
        require(type(source) is dict and _identifier(source.get("repo"))
                and _path(source.get("path")), _INVALID)
        if "pointer" in source:
            require(set(source) == {"repo", "path", "pointer"} and _text(source["pointer"], 512), _INVALID)
            try:
                pointer_parts(source["pointer"])
            except ValueError:
                raise Error(_INVALID) from None
        else:
            require(set(source) == {"repo", "path", "before", "after"}
                    and all(_text(source[key], 256) for key in ("before", "after"))
                    and (source["before"] or source["after"]), _INVALID)


def _git(directory, deadline, *args, data=b""):
    env = dict(PATH=os.environ["PATH"], GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="",
               GIT_LITERAL_PATHSPECS="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    left = deadline - monotonic()
    require(left > 0, "source_budget")
    p = subprocess.run(
        ["git", "--no-replace-objects", "--git-dir=" + str(directory),
         "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull, *args],
        input=data, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=left,
    )
    require(p.returncode == 0, "source_unavailable")
    return p.stdout


def _pin(root, branch, deadline):
    root = Path(root)
    require(root.is_absolute() and not root.is_symlink() and root.is_dir()
            and not (root / ".git").is_symlink() and _identifier(branch), "source_unavailable")
    directory = root / ".git" if (root / ".git").is_dir() else root
    rev = _git(directory, deadline, "rev-parse", "--verify", "--end-of-options",
               "refs/heads/" + branch + "^{commit}").strip()
    require(re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?", rev), "source_unavailable")
    return directory, rev.decode("ascii")


def _read(directory, rev, paths, remaining, deadline):
    """Use exact pathspecs for metadata, then fetch only approved raw blob IDs."""
    files = {}
    wanted = []
    for path in paths:
        if PRIVATE.search(path):
            files[path] = (None, "skipped")
        else:
            wanted.append(path)
    if not wanted:
        return files, remaining
    meta = _git(directory, deadline, "ls-tree", "-lz", "--full-tree", rev, "--", *wanted)
    blobs = []
    for row in meta.split(b"\0")[:-1]:
        attributes, raw_path = row.split(b"\t", 1)
        path = raw_path.decode()
        mode, kind, oid, size = attributes.split()
        require(path in wanted and path not in files, "source_unavailable")
        if mode not in (b"100644", b"100755") or kind != b"blob":
            files[path] = (None, "skipped")
        elif int(size) > min(MAX_FILE, remaining):
            files[path] = (None, "source_budget")
        else:
            remaining -= int(size)
            blobs.append((path, oid, int(size)))
            files[path] = (None, "source_unavailable")
    if blobs:
        buf = _git(directory, deadline, "cat-file", "--batch",
                   data=b"".join(oid + b"\n" for _, oid, _ in blobs))
        offset = 0
        for path, oid, size in blobs:
            header = oid + b" blob " + str(size).encode() + b"\n"
            require(buf.startswith(header, offset), "source_unavailable")
            offset += len(header)
            data = buf[offset:offset+size]
            offset += size + 1
            try:
                files[path] = (None, "skipped") if b"\0" in data else (data.decode(), None)
            except UnicodeDecodeError:
                files[path] = (None, "skipped")
        require(offset == len(buf), "source_unavailable")
    return files, remaining


def _literal(text, source, kind):
    before, after = source["before"], source["after"]
    found = None
    for line in text.splitlines():
        pos = line.find(before)
        if pos < 0 or (not before and after not in line):
            continue
        if found is not None:
            return None, "ambiguous"
        start = pos + len(before)
        stop = line.find(after, start) if after else len(line)
        if stop < 0:
            return None, "invalid"
        # Distinguish delimiters repeated within one line from a single
        # quoted value whose opening and closing markers are identical.
        if before and (line.find(before, start, stop) >= 0
                       or line.find(before, stop + len(after)) >= 0):
            return None, "ambiguous"
        found = line[start:stop].strip()
    if found is None:
        return None, "absent"
    if kind == "integer" and re.fullmatch(r"[+-]?[0-9]{1,16}", found):
        found = int(found)
    elif kind == "boolean" and found.lower() in ("true", "false"):
        found = found.lower() == "true"
    return found, None


def _json(text, pointer):
    try:
        node = parse_json(text)
    except ValueError:
        return None, "invalid"
    for key in pointer_parts(pointer):
        if isinstance(node, dict) and key in node:
            node = node[key]
        elif (isinstance(node, list) and re.fullmatch(r"0|[1-9][0-9]{0,7}", key)
              and int(key) < len(node)):
            node = node[int(key)]
        else:
            return None, "absent"
    return node, None


def observations(project, fields):
    """One projection per configured selector. A gap conveys no authority."""
    require(type(fields) is dict and len(fields) <= 64, _INVALID)
    grouped = {}
    requests = []
    for name, field in fields.items():
        validate(field)
        for source in field.get("sources", []):
            require(len(requests) < 128, _INVALID)
            requests.append((name, field["type"], source))
            grouped.setdefault(source["repo"], set()).add(source["path"])

    deadline = monotonic() + MAX_SECONDS
    remaining = MAX_TOTAL
    snapshots = {}
    for repo, paths in sorted(grouped.items()):
        root = project.get("mirrors", {}).get(repo)
        rev = None
        try:
            require(root, "missing_repository")
            directory, rev = _pin(root, project.get("branch"), deadline)
            files, remaining = _read(directory, rev, sorted(paths), remaining, deadline)
            snapshots[repo] = rev, files, "absent"
        except Error as exc:
            snapshots[repo] = rev, {}, exc.code
        except subprocess.TimeoutExpired:
            snapshots[repo] = rev, {}, "source_budget"
        except (OSError, ValueError, TypeError):
            snapshots[repo] = rev, {}, "source_unavailable"

    rows = []
    for name, kind, source in requests:
        repo, path = source["repo"], source["path"]
        rev, files, default = snapshots[repo]
        text, gap = files.get(path, (None, default))
        row = dict(field=name, repo=repo, path=path, revision=rev)
        if not gap:
            row["content"] = digest(text.encode())
            if monotonic() >= deadline:
                gap = "source_budget"
            else:
                if "pointer" in source:
                    value, gap = _json(text, source["pointer"])
                else:
                    value, gap = _literal(text, source, kind)
                if not gap and valid(kind, value):
                    row["value"] = value
                elif not gap:
                    gap = "invalid"
        if gap:
            row["gap"] = gap
        rows.append(row)
    return rows
