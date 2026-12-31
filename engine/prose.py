"""Plain sentences of a project's own documents, in whole paragraphs with the headings above them."""

import math
import re
from collections import Counter

FILES = (".md", ".mdx", ".rst", ".adoc")
KIND = "prose"
LONGEST = 1000
ALONE = re.compile(r"(?:[-*+]|\d+[.)])\s|\|")
RULE = re.compile(r"([=\-~^*#+|_.:`])[\s|:\-+=]*\1*$")
NAMED = re.compile(r"(?i)pass(?:word|wd|phrase|code)|secret|token|credential|(?:private|api|access).?key|bearer")
# "Never log a password" is a rule. "The password is swordfish" is not, and neither is anything that looks made up by a machine.
GIVEN = re.compile(r"(?i)(?:pass(?:word|wd|phrase|code)|secret|token|credential|key|bearer)s?\b[\"'`*_)]*\s*(?:[:=]|\b(?:is|are|was)\b)\s*\S"
                   r"|bearer\s+(?=\S*\d)\S{6}|://[^/\s]+@|\b(?!(?:sha|ed|base|utf|aes|rsa|oauth|ipv)\d+\b)(?=\w*[a-z])(?=\w*\d)\w{6,}")


def holds_value(text, heading=""):
    """Whether a paragraph may hold a credential, and not only speak of one. In doubt it does."""
    from delivery_checks import SECRET

    named = NAMED.search(text) or NAMED.search(heading) and len(text.split()) < 4  # "Admin password" above a lone word.
    return bool(SECRET.search((heading + " " + text).encode(errors="replace")) or named and GIVEN.search(text)
                or NAMED.search(heading) and GIVEN.search(heading))


def _pieces(text):
    while len(text) > LONGEST:
        cut = max(text.rfind(". ", 0, LONGEST) + 1, text.rfind(" ", 0, LONGEST) if ". " not in text[:LONGEST] else 0) or LONGEST
        yield text[:cut].strip()
        text = text[cut:].strip()
    if text:
        yield text


def paragraphs(body):
    """Yield line, headings and text. A list item and a table row stand alone, and code is left to the index of code."""
    held, start, above, fence = [], 0, [], None

    def flush():
        text = " ".join(held)
        held.clear()
        for piece in _pieces(text):
            yield start, " > ".join(name for _, name in above), piece

    for number, line in enumerate(body.splitlines(), 1):
        text = line.strip()
        mark = text[:3] if text[:3] in ("```", "~~~") else None
        if mark and fence in (None, mark):
            yield from flush()
            fence = None if fence else mark
            continue
        if fence:
            continue
        title = re.match(r"(#{1,6}|={1,6})\s+(\S.*?)[\s#=]*$", text)
        if title:
            yield from flush()
            level = len(title[1])
            above = [row for row in above if row[0] < level] + [(level, title[2])]
            continue
        if not text or RULE.match(text):
            yield from flush()
            continue
        if ALONE.match(text):
            yield from flush()
        if not held:
            start = number
        held.append(text)
    yield from flush()


def rows(ref, body):
    """The searchable paragraphs, and how many were left out because they may hold a credential."""
    found = list(paragraphs(body))
    kept = [dict(**ref, line=line, text=text, heading=heading, kind=KIND)
            for line, heading, text in found if not holds_value(text, heading)]
    return kept, len(found) - len(kept)


def rank(found, query, words, limit, also=()):
    """The paragraphs that fit best. A rare word says more than a common one, in any language (BM25).

    `also` holds other names for what was asked. They count half, so the words somebody used come first.
    """
    asked = set(words(query).split())
    terms = asked | set(also)
    pages = [(row, Counter(words(" ".join((row["text"], row["path"], row.get("heading", "")))).split())) for row in found]
    if not pages or not terms:
        return []
    used = {term: sum(term in page for _, page in pages) for term in terms}
    weight = {term: math.log(1 + (len(pages) - n + .5) / (n + .5)) * (1 if term in asked else .5)
              for term, n in used.items() if n}
    usual = sum(page.total() for _, page in pages) / len(pages)
    phrase, scored = " " + words(query) + " ", []
    for row, page in pages:
        score = sum(w * page[term] * 2.2 / (page[term] + 1.2 * (.25 + .75 * page.total() / usual))
                    for term, w in weight.items() if term in page)
        if score:
            scored.append((-(phrase in " " + words(row["text"]) + " "), -score, row["repo"], row["path"], row["line"], row["text"], row))
    return [item[-1] for item in sorted(scored, key=lambda item: item[:-1])[:limit]]
