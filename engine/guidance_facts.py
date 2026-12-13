"""Compare narrowly attributed instruction claims with one in-memory Git snapshot."""

import json
import re
from decimal import Decimal, InvalidOperation

MAX_FILES = 32_768
MAX_GUIDANCE = 2_000_000
MAX_CLAIMS = 256
MAX_LINE = 4096
MAX_SOURCE = 512_000
MAX_READ = 4_000_000

_SOURCE = "<!-- mw-source:"
_MARKER = "<!-- mw-fact:"
_PATH = re.compile(r"[A-Za-z0-9_@.+/-]{1,320}")
_SHORT = re.compile(r"([A-Za-z0-9_@.+/-]{1,320})(#[^\s=]*|:[0-9]{1,8})\s*=\s*(.+)")
_LABEL = re.compile(r"`?([A-Za-z0-9_@.+/-]{1,310}\.json)`?\s+(version|fontFamily)\s*:\s*(.+)")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?")
_FENCE = re.compile(r"^(`{3,}|~{3,})")

_DETAILS = {
    "invalid_excerpt": "Expected a safe source path and an immediate fenced, nonblank excerpt.",
    "stale_excerpt": "Documented lines are absent from the referenced source.",
    "invalid_fact": "Invalid fact declaration or unsafe reference.",
    "missing_fact_source": "Referenced file unavailable in the snapshot.",
    "unreadable_fact_source": "Referenced JSON is invalid or ambiguous.",
    "missing_fact_pointer": "Referenced key, array index or line unavailable.",
    "moved_fact": "Literal found at a different line. Review the reference.",
    "stale_fact": "Recorded value differs from its referenced source.",
    "fact_scan_limit": "Fact review incomplete because the scan reached a resource limit.",
}


def _safe(path):
    return (isinstance(path, str) and _PATH.fullmatch(path)
            and all(part not in ("", ".", "..") for part in path.split("/")))


def _guidance(path):
    parts = path.split("/")
    return (parts[-1].upper() in ("AGENTS.MD", "CLAUDE.MD", "SKILL.MD")
            or ("skills" in parts[:-1] and path.lower().endswith(".md")))


def _reject(*_):
    raise ValueError()


def _object(items):
    result = {}
    for key, value in items:
        if key in result:
            _reject()
        result[key] = value
    return result


def _parse(text):
    # JSON decoder recursion limits vary between supported Python versions.
    depth = 0
    quoted = escaped = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > 64:
                _reject()
        elif char in "]}":
            depth -= 1
    try:
        return json.loads(text, object_pairs_hook=_object, parse_constant=_reject, parse_float=Decimal)
    except (RecursionError, InvalidOperation, OverflowError):
        raise ValueError() from None


def _declaration(line):
    """Return None for prose. Explicit malformed declarations always raise."""
    if line.startswith(_MARKER):
        if not line.endswith("-->"):
            _reject()
        return _parse(line[len(_MARKER):-3])
    if line.startswith(("- ", "* ", "+ ")):
        line = line[2:].strip()
    match = _SHORT.fullmatch(line)
    if match:
        source, selector, encoded = match.groups()
        value = _parse(encoded)
        if selector.startswith("#"):
            return dict(source=source, pointer=selector[1:], equals=value)
        return dict(source=source, line=int(selector[1:]), equals=value)
    match = _LABEL.fullmatch(line)
    if match:
        source, field, encoded = match.groups()
        if field == "version" and _VERSION.fullmatch(encoded):
            value = encoded
        elif encoded.startswith('"'):
            value = _parse(encoded)
        else:
            return None
        return dict(source=source, pointer="/" + field, equals=value)
    return None


def _parts(pointer):
    if not isinstance(pointer, str) or (pointer and not pointer.startswith("/")):
        _reject()
    if re.search(r"~(?![01])", pointer) or pointer.count("/") > 64:
        _reject()
    return [p.replace("~1", "/").replace("~0", "~") for p in pointer.split("/")[1:]]


def _validate(fact):
    if not isinstance(fact, dict) or not _safe(fact.get("source")):
        _reject()
    if set(fact) == {"source", "pointer", "equals"}:
        _parts(fact["pointer"])
        if isinstance(fact["equals"], (list, dict)):
            _reject()
    elif set(fact) == {"source", "line", "equals"}:
        expected = fact["equals"]
        if (type(fact["line"]) is not int or not 1 <= fact["line"] <= 10**8
                or not isinstance(expected, str) or not expected.strip() or "\n" in expected or "\r" in expected):
            _reject()
    else:
        _reject()


def _check(fact, text):
    if "excerpt" in fact:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        return None if f"\n{fact['excerpt']}\n" in f"\n{normalized}\n" else "stale_excerpt"
    expected = fact["equals"]
    if "line" in fact:
        index = fact["line"] - 1
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if lines[-1] == "":
            lines.pop()
        if index < len(lines) and lines[index] == expected:
            return None
        if lines.count(expected) == 1:
            return "moved_fact"
        return "missing_fact_pointer" if index >= len(lines) else "stale_fact"

    try:
        actual = _parse(text)
    except ValueError:
        return "unreadable_fact_source"
    for key in _parts(fact["pointer"]):
        if isinstance(actual, dict) and key in actual:
            actual = actual[key]
        elif (isinstance(actual, list) and re.fullmatch(r"0|[1-9][0-9]{0,7}", key)
              and int(key) < len(actual)):
            actual = actual[int(key)]
        else:
            return "missing_fact_pointer"
    # JSON booleans and numbers differ even though Python equates True and 1.
    if type(actual) is bool and type(expected) is not bool:
        return "stale_fact"
    if type(expected) is bool and type(actual) is not bool:
        return "stale_fact"
    return None if actual == expected else "stale_fact"


def _excerpt(lines, start, marker):
    if not marker.endswith("-->"):
        return None
    source = marker[len(_SOURCE):-3].strip()
    if not _safe(source) or start >= len(lines):
        return None
    match = _FENCE.match(lines[start].strip())
    if not match:
        return None
    fence = match[1]
    # The outer scanner visits this fence normally and ignores declarations inside it.
    for end in range(start + 1, len(lines)):
        line = lines[end].strip()
        if len(line) >= len(fence) and not line.strip(fence[0]):
            block = "\n".join(lines[start + 1:end])
            return dict(source=source, excerpt=block) if block.strip() else None
    return None


def scan(files, coverage=None):
    """Return findings only. No includes, path resolution, execution or network."""
    findings = []
    stats = {} if coverage is None else coverage
    stats.update(declared=0, matched=0, excerpts=0)

    def emit(code, path, line, source):
        findings.append(dict(code=code, path=path, line=line, source=source, detail=_DETAILS[code]))

    if len(files) > MAX_FILES:
        emit("fact_scan_limit", "AGENTS.md", 1, "AGENTS.md")
        return findings
    guidance = []
    for path, body in files.items():
        if not isinstance(path, str) or not path.lower().endswith(".md"):
            continue
        if _guidance(path) or (isinstance(body, str) and (_MARKER in body or _SOURCE in body)):
            guidance.append(path)
    budget = MAX_GUIDANCE
    read = MAX_READ
    for path in sorted(guidance, key=lambda p: (not _guidance(p), p)):
        if len(findings) >= MAX_CLAIMS:
            emit("fact_scan_limit", "AGENTS.md", 1, "AGENTS.md")
            return findings
        text = files[path]
        if not _safe(path):
            emit("invalid_fact", "AGENTS.md", 1, "AGENTS.md")
            continue
        if not isinstance(text, str) or len(text) > budget:
            emit("fact_scan_limit", path, 1, path)
            return findings
        budget -= len(text)
        fence = None
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        shorthand = _guidance(path)
        for number, raw in enumerate(lines, 1):
            line = raw.strip()
            if fence:
                if len(line) >= len(fence) and not line.strip(fence[0]):
                    fence = None
                continue
            match = _FENCE.match(line)
            if match:
                fence = match[1]
                continue
            if not shorthand and not line.startswith((_SOURCE, _MARKER)):
                continue
            if len(line) > MAX_LINE:
                emit("fact_scan_limit", path, number, path)
                return findings
            excerpt = line.startswith(_SOURCE)
            if excerpt:
                fact = _excerpt(lines, number, line)
                stats["excerpts"] += 1
            else:
                try:
                    fact = _declaration(line)
                    if fact is None and not line.startswith(_MARKER):
                        continue
                    _validate(fact)
                except ValueError:
                    if not line.startswith(_MARKER):
                        continue
                    fact = None
            stats["declared"] += 1
            if stats["declared"] > MAX_CLAIMS or len(findings) >= MAX_CLAIMS:
                emit("fact_scan_limit", path, number, path)
                return findings
            if fact is None:
                emit("invalid_excerpt" if excerpt else "invalid_fact", path, number, path)
                continue
            source = fact["source"]
            body = files.get(source)
            if not isinstance(body, str):
                emit("missing_fact_source", path, number, source)
                continue
            if len(body) > min(read, MAX_SOURCE):
                emit("fact_scan_limit", path, number, source)
                continue
            read -= len(body)
            code = _check(fact, body)
            if code:
                emit(code, path, number, source)
            else:
                stats["matched"] += 1
    return findings
