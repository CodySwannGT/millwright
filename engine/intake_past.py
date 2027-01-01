"""Where a project's past is kept: its tickets, its pull requests, and the finished changes that name one.

The factory only points. A session reads there what it is allowed to read, with the tools it has. Nothing here is fetched.
"""
from pathlib import Path
import re
from urllib.parse import urlsplit

from core import Error
import delivery_checks
import trackers

COMMITS, CHANGES = 3000, 200
_NUMBER = re.compile(r"(?<![\w&/#])(?:(?P<repo>[\w.-]{1,80}/[\w.-]{1,80})?#(?P<no>[1-9]\d{0,6})"
                     r"|!(?P<merge>[1-9]\d{0,6})|(?P<team>[A-Z][A-Z0-9]{1,9})-(?P<key>[1-9]\d{0,6}))\b(?!\.\d)")
# Written like a ticket of a team, and never one.
_NO_TEAM = frozenset("AES CVE CWE EC ES GPT HTTP IEC IEEE ISO KB MD PEP RFC RS RSA SHA SLA TLS UTF WCAG".split())


def numbers(message):
    """Tickets and pull requests that a commit message names, in any of the common ways. A hint, not a link."""
    return list(dict.fromkeys(m[0] for m in _NUMBER.finditer(message) if m["team"] not in _NO_TEAM))[:10]


def address(path):
    """Where people find this repository. The mirror often comes from a checkout, and that one knows the address."""
    from delivery import git
    for _ in range(4):
        try:
            found = git(path, "config", "--local", "--get", "remote.origin.url")
        except Error:
            return None
        if "://" not in found and (short := re.fullmatch(r"(?:[\w.-]+@)?([\w.-]+\.[a-z]+):(?!//)([^\s:]+)", found)):
            return _tidy(short[1] + "/" + short[2])
        if "://" in found and not found.startswith("file:"):
            try:
                url = urlsplit(found)
                return _tidy(url.hostname + url.path) if url.hostname else None
            except ValueError:
                return None
        path = str(Path(path, found.removeprefix("file://")))
    return None


def _tidy(text):
    text = text.strip("/").removesuffix(".git")
    return text if re.fullmatch(r"[\w./~+-]{3,300}", text) and not delivery_checks.SECRET.search(text.encode()) else None


def changes(p, tasks=()):
    """Finished changes that name a ticket or a pull request: those of the given tasks first, then the newest."""
    from delivery import git
    first = {revision: task["id"] for task in tasks for revision in task.get("holds", [task["done"]]) if "did" not in task}
    rows, total = [], 0
    for repo, mirror in sorted(p["mirrors"].items()):
        try:
            log = git(mirror, "log", "-n", str(COMMITS), "-z", "--format=%H %ct %B", "refs/heads/" + p["branch"], binary=True)
        except Error:
            continue
        for entry in log.decode(errors="replace").split("\0"):
            revision, at, message = [*entry.split(" ", 2), "", ""][:3]
            if not at.isdigit():
                continue
            total += 1
            if named := numbers(message):
                title = " ".join(message.split("\n", 1)[0].split())[:200]
                rows.append(dict(repo=repo, commit=revision, at=int(at), names=named, **(dict(task=first[revision]) if revision in first else {}),
                                 title="" if delivery_checks.SECRET.search(title.encode()) else title))
    rows.sort(key=lambda row: ("task" not in row, -row["at"]))
    return rows[:CHANGES], len(rows), total


def view(c, p, tasks=()):
    found, named, total = changes(p, tasks)
    lists = [dict(id=key, provider=route["provider"], where=route["target"]) for key in trackers.of(p)
             if (route := c.get("route", key)) and isinstance(route.get("target"), str)]
    return dict(repositories=[dict(repo=repo, **({"address": where} if (where := address(mirror)) else {}))
                              for repo, mirror in sorted(p["mirrors"].items())],
                issues=lists, changes=found, named=named, looked_through=total)
