"""What a project's own documents say, in whole paragraphs with the headings above them."""

import math
import re
from collections import Counter
from typing import NamedTuple

import credential_text

FILES = (".md", ".mdx", ".rst", ".adoc")
KIND = "prose"
LONGEST, TITLE, TRAIL = 1000, 200, 300
_ITEM = re.compile(r"(?:[-*+]|\d{1,9}[.)])\s+")
_TITLE = re.compile(r"(#{1,6}|={1,6})\s+(\S.*)")
_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")


class Piece(NamedTuple):
    line: int
    end: int
    above: tuple  # The headings it stands under. A heading is the last of its own.
    text: str
    form: str     # title, text, item, row or code
    indent: int


class _Reader:
    """Go through a document once. The time depends only on its size, whatever a line holds."""

    def __init__(self, style):
        self.style, self.found = style, []
        self.held, self.start, self.form, self.indent = [], 0, "text", 0
        self.titles, self.marks, self.over, self.fence, self.table = [], [], None, None, False

    def add(self, number, text, form="text", indent=0):
        if not self.held:
            self.start, self.form, self.indent = number, form, indent
        self.held.append(text)

    def flush(self, end):
        text = "\n".join(self.held).rstrip()
        if text:
            self.found.append(Piece(self.start, end, tuple(name for _, name in self.titles), text, self.form, self.indent))
        self.held, self.form = [], "text"

    def title(self, level, name, shown, start, end):
        self.held, self.form = [], "text"
        if len(name) > TITLE:  # Too long for a heading, and still worth finding.
            self.add(start, name)
            self.flush(end)
        self.titles = [row for row in self.titles if row[0] < level] + [(level, name[:TITLE])]
        self.found.append(Piece(start, end, tuple(name for _, name in self.titles), shown[:TITLE], "title", 0))

    def underlined(self, mark, number):
        """The level that a line such as ===== gives to the text above it, if it does."""
        name = " ".join(self.held)
        if not name or self.form != "text" or len(mark) < 2 or len(name) > TITLE:
            return None
        if self.style == "md":
            return {"=": 1, "-": 2}.get(mark[0])
        if len(self.held) > 1:
            return None
        if self.style == "adoc":
            fits = abs(len(name) - len(mark)) <= 2 and name[0] not in "[."
            return "=-~^+".index(mark[0]) + 1 if fits and mark[0] in "=-~^+" else None
        if len(mark) < min(4, len(name)):
            return None
        kind = (mark[0], self.over == (mark[0], self.start - 1))
        if kind not in self.marks:
            self.marks.append(kind)
        return self.marks.index(kind) + 1

    def rule(self, number, text):
        """A line without a letter or digit ends a paragraph, or says what the text above it is."""
        same = len(set(text)) == 1
        if same and (level := self.underlined(text, number)):
            name = " ".join(self.held)
            self.title(level, name, name, self.start, number)
        elif same or self.form != "text":
            self.flush(number - 1)
            if self.style == "adoc" and same and text[0] in "-." and len(text) > 3:
                self.fence = text
        # Any other such line belongs to a table that has no outer lines, so its rows stay with their header.
        self.over = (text[0], number) if same else None

    def heading(self, line, text):
        found = _TITLE.match(text) if self.style != "rst" and len(line) - len(line.lstrip()) < 4 else None
        if not found or found[1][0] == "=" and self.style != "adoc":
            return None
        name = found[2].rstrip()
        bare = name.rstrip("#=")
        return len(found[1]), bare.rstrip() if bare != name and (not bare or bare[-1].isspace()) else name

    def read(self, body):
        lines = body.splitlines()
        first = self.front(lines)
        for number, line in enumerate(lines[first:], first + 1):
            text = line.strip()
            if self.fence:
                if text and set(text) == {self.fence[0]} and len(text) >= len(self.fence):
                    self.flush(number - 1)
                    self.fence = None
                elif text or self.held:
                    self.add(number, line.rstrip(), "code")
            elif self.style != "rst" and (found := _FENCE.match(_ITEM.sub("", text, 1))) and "`" not in found[2]:
                self.flush(number - 1)
                self.fence = found[1]
            elif not text:
                if not self.table:
                    self.flush(number - 1)
            elif not any(map(str.isalnum, text)):
                self.rule(number, text)
            elif found := self.heading(line, text):
                self.table = False
                self.flush(number - 1)
                self.title(*found, text, number, number)
            else:
                form = "row" if text[0] == "|" else "item" if _ITEM.match(text) else "text"
                if form != "text":
                    self.flush(number - 1)
                self.add(number, text, form, len(line) - len(line.lstrip()))
                low = text.lower()
                self.table = "</table" not in low and (self.table or low.startswith("<table"))
        self.flush(len(lines))
        return self.found

    def front(self, lines):
        """The settings between two --- lines at the top. Return how many lines they take."""
        if self.style != "md" or not lines or lines[0].rstrip() != "---":
            return 0
        end = next((n for n, line in enumerate(lines[1:], 2) if line.rstrip() in ("---", "...")), 0)
        for number, line in enumerate(lines[1:max(end - 1, 1)], 2):
            if line.strip():
                self.add(number, line.strip())
        self.flush(end - 1)
        return end


def read(body, path="page.md"):
    """The pieces of a document in order. A list item, a table row and a block of code stand alone."""
    style = "rst" if path.lower().endswith(".rst") else "adoc" if path.lower().endswith(".adoc") else "md"
    return _Reader(style).read(body)


def spoken(row):
    """Whether a row of the index holds what the project calls things. Lines of code and settings may hold a value."""
    return row["kind"] != "observed" or row["path"].lower().endswith(FILES)


def near(found):
    """Yield each piece, and whether a credential is named in its section or in a heading above it.

    A value often stands apart from its name: in the next paragraph, in a table column, or below a heading. What stands
    above the first subheading counts for the subsections too, but there only for a few lone words, tables and commands.
    """
    section, above = [], []

    def told():
        at = section[0].above
        above[:] = [other for other in above if at[:len(other)] == other and at != other]
        titled, own = any(map(credential_text.near, at)), any(credential_text.near(piece.text) for piece in section)
        for piece in section:
            yield piece, titled or own or bool(above) and (piece.form in ("row", "code") or len(piece.text.split()) < 8)
        if own and at:
            above.append(at)

    for piece in found:
        if section and piece.form == "title":
            yield from told()
            section = []
        section.append(piece)
    if section:
        yield from told()


def _cut(text, code):
    """Yield the parts of a long text, each with the number of lines before it."""
    flat, start = text if code else text.replace("\n", " "), 0
    while len(flat) - start > LONGEST:
        marks = ("\n",) if code else (". ", " ")
        cut = next((at + 1 for mark in marks if (at := flat.rfind(mark, start, start + LONGEST)) > start), start + LONGEST)
        yield text.count("\n", 0, start), flat[start:cut].strip()
        start = cut + (len(flat[cut:cut + 100]) - len(flat[cut:cut + 100].lstrip("\n" if code else None)))
    if flat[start:].strip():
        yield text.count("\n", 0, start), flat[start:].rstrip() if code else flat[start:].strip()


def rows(ref, body):
    """The searchable pieces, the headings, and the lines near a credential. Rows marked `near` still need `hide`."""
    pieces, titles, lines = [], [], set()
    for piece, named in near(read(body, ref["path"])):
        mark = dict(near=True) if named else {}
        if named:
            lines.update(range(piece.line, piece.end + 1))
        if piece.form == "title":
            titles.append(dict(**ref, line=piece.line, text=piece.text, kind="observed", **mark))
            continue
        heading = " > ".join(piece.above)[-TRAIL:]
        pieces.extend(dict(**ref, line=piece.line + down, text=text, heading=heading, kind=KIND, **mark)
                      for down, text in _cut(piece.text, piece.form == "code"))
    return pieces, titles, lines


def rank(found, query, words, limit, also=()):
    """The pieces that fit best. A rare word says more than a common one, in any language with spaces between words (BM25).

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
