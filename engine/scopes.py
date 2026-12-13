"""Compare fnmatch path languages for project admission, reservation and actual edits."""

import fnmatch
from functools import lru_cache


def qualified(pattern):
    # Legacy bare names match files in any project root. A qualified rule
    # never also matches a path with an extra repository prefix.
    return pattern if "/" in pattern else "*/" + pattern


def matches(path, patterns):
    return any(fnmatch.fnmatchcase(path, qualified(rule)) for rule in patterns)


def tokens(pattern):
    i = 0
    while i < len(pattern):
        j = i + 1
        if pattern[i] == "[":
            k = j + int(pattern.startswith("!", j))
            k += int(pattern.startswith("]", k))
            end = pattern.find("]", k)
            if end >= 0:
                j = end + 1
        yield pattern[i:j]
        i = j


def closure(states):
    result = set(states)
    for pattern, i in states:
        while i < len(pattern) and pattern[i] == "*":
            i += 1
            result.add((pattern, i))
    return frozenset(result)


def advance(states, char):
    nxt = set()
    for pattern, i in states:
        if i == len(pattern):
            continue
        if pattern[i] == "*":
            nxt.add((pattern, i))
        elif fnmatch.fnmatchcase(char, pattern[i]):
            nxt.add((pattern, i + 1))
    return closure(nxt)


def accepts(states):
    return any(i == len(pattern) for pattern, i in states)


@lru_cache(maxsize=2048)
def witness(pattern, rules, intersection):
    """Does any path match pattern AND (rules if intersection else NOT rules)?

    A product walk compares even patterns that overlap only on future files.
    Literal and bracket endpoints partition Unicode into equivalent inputs.
    If the work bound is exhausted, assume a conflict or refuse expansion.
    """
    if pattern in rules:
        return intersection
    if not any(c in pattern for c in "*?["):
        return any(fnmatch.fnmatchcase(pattern, r) for r in rules) == intersection
    if sum(map(len, rules)) + len(pattern) > 8192:
        return True
    alphabet = {chr(1)}
    for part in (pattern, *rules):
        for char in part:
            alphabet.add(char)
            if ord(char) < 0x10ffff:
                alphabet.add(chr(ord(char) + 1))
    left = closure({(tuple(tokens(pattern)), 0)})
    right = closure({(tuple(tokens(s)), 0) for s in rules})
    pending, seen = [(left, right)], {(left, right)}
    budget = 500000
    while pending:
        a, b = pending.pop()
        if accepts(a) and accepts(b) == intersection:
            return True
        budget -= len(alphabet) * (len(a) + len(b))
        if budget < 0:
            return True
        for char in alphabet:
            x = advance(a, char)
            if not x:
                continue
            y = advance(b, char)
            if (y or not intersection) and (x, y) not in seen:
                pending.append((x, y))
                seen.add((x, y))
    return False


def within(request, allowed):
    rules = tuple(map(qualified, allowed))
    return all(not witness(qualified(p), rules, False) for p in request)


def overlaps(left, right):
    rules = tuple(map(qualified, right))
    return any(witness(qualified(p), rules, True) for p in left)
