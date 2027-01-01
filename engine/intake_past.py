"""Where a project's past is kept: its tickets, its pull requests, and the finished changes that name one.

The factory only points. A session reads there what it is allowed to read, with the tools it has. Nothing here is fetched.
"""
from pathlib import Path
import re
from urllib.parse import urlsplit

import credential_text
import trackers

COMMITS, CHANGES, OF_ONE = 3000, 200, 20
START, END = 4000, 2000  # So much of a message is read. Most names stand in its first line or at its end.
_NUMBER = re.compile(r"[#!][1-9]\d{0,6}\b(?!\.\d)")
_PATH = re.compile(r"[\w.-]+(?:/[\w.-]+){1,5}")  # In front of a number: another repository.
_NAMED = re.compile(
    r"(?<![\w&/#])(?:(?:PR|MR|[Pp]ull [Rr]equest|[Mm]erge [Rr]equest) [1-9]\d{0,6}|(?P<team>[A-Z][A-Z0-9]{1,9})-[1-9]\d{0,6})\b(?!\.\d)"
    # In a link, the word before the number says what it is.
    r"|(?<=/)(?:pull|pulls|pull-requests|pullrequest|merge_requests|issues|issue|work_items|browse)/"
    r"(?:[1-9]\d{0,6}|(?P<linked>[A-Z][A-Z0-9]{1,9}-[1-9]\d{0,6}))\b")
# Written like a ticket of a team, and never one.
_NO_TEAM = re.compile("AES|COVID|CVE|CWE|EC|ES|FY[0-9]*|GPT|H[12]|HTTP|IEC|IEEE|ISO|KB|MD|PEP|Q[1-4]|RFC|RS|RSA|SHA|SLA|TLS|UTF|WCAG")


def numbers(message):
    """Tickets and pull requests that a commit message names, in the common ways. A hint, not a link."""
    if len(message) > START + END:
        message = message[:START] + "\n" + message[-END:]
    found = [(m.start(), m["linked"] or m[0]) for m in _NAMED.finditer(message) if not _NO_TEAM.fullmatch(m["team"] or "")]
    for m in _NUMBER.finditer(message):
        # Going back from the sign reads no letter twice. A search for the path from its start would, for every letter.
        start = m.start()
        while start and (message[start - 1].isalnum() or message[start - 1] in "_./-"):
            start -= 1
        path = message[start:m.start()].lstrip(".-")
        if message[start - 1:start] not in ("&", "#") and (not path or _PATH.fullmatch(path)):
            found.append((start, m[0] if _leaks(path) else path + m[0]))
    return list(dict.fromkeys(name for _, name in sorted(found)))[:10]


def address(path):
    """Where people find this repository. The mirror often comes from a checkout, and that one knows the address."""
    from delivery import git
    from guardrail_answers import UNREADABLE

    for _ in range(4):
        try:
            found = git(path, "config", "--local", "--get", "remote.origin.url")
        except UNREADABLE:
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
    return text if re.fullmatch(r"[\w./~+-]{3,300}", text) and not _leaks(text) else None


def _leaks(text):
    return next(credential_text.values(text), None) is not None


def _log(mirror, *which):
    """Each commit, its time and what its message says."""
    from delivery import git

    log = git(mirror, "log", "-z", "--format=%H %ct %B", *which, binary=True)
    for entry in log.decode(errors="replace").split("\0"):
        revision, at, message = [*entry.split(" ", 2), "", ""][:3]
        if at.isdigit():
            yield revision, int(at), message


def _title(message):
    import intake

    title = " ".join(intake._HIDDEN.sub("", message.split("\n", 1)[0][:2000]).split())
    return "" if _leaks(title) else title[:200]


def changes(p, tasks=()):
    """Finished changes that name a ticket or a pull request: those of the given tasks first, then the newest."""
    from guardrail_answers import UNREADABLE

    rows, total, unreadable = [], 0, []
    for repo, mirror in sorted(p["mirrors"].items()):
        # A merge can hold hundreds of commits. Its own and the last few lead to where people talked about it.
        first = {revision: task["id"] for task in tasks if "did" not in task and task["repo"] == repo
                 for revision in [task["done"], *task.get("holds", [])[:OF_ONE]]}
        try:
            found = list(_log(mirror, "-n", str(COMMITS), "refs/heads/" + p["branch"]))
        except UNREADABLE:
            unreadable.append(repo)
            continue
        total += len(found)
        seen = {revision for revision, _, _ in found}
        if older := [revision for revision in first if revision not in seen]:
            try:
                found += _log(mirror, "--no-walk", *older)
            except UNREADABLE:
                pass  # A rewritten history no longer has them. The rest still helps.
        for revision, at, message in found:
            if named := numbers(message):
                rows.append(dict(repo=repo, commit=revision, at=at, names=named, title=_title(message),
                                 **(dict(task=first[revision]) if revision in first else {})))
    rows.sort(key=lambda row: ("task" not in row, -row["at"]))
    return rows[:CHANGES], len(rows), total, unreadable


def view(c, p, tasks=()):
    found, named, total, unreadable = changes(p, tasks)
    lists = [dict(id=key, provider=route["provider"], where=route["target"]) for key in trackers.of(p)
             if (route := c.get("route", key)) and isinstance(route.get("target"), str)]
    return dict(repositories=[dict(repo=repo, **({"address": where} if (where := address(mirror)) else {}))
                              for repo, mirror in sorted(p["mirrors"].items())],
                issues=lists, changes=found, named=named, looked_through=total,
                **(dict(unreadable=unreadable) if unreadable else {}))
