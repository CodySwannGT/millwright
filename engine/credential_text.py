"""Keep credentials out of what the factory repeats, without guessing which sentence holds one.

Near a word such as "password", only ordinary words are shown and those that the project also uses elsewhere. A real
value is hardly ever one of them. A person still has to keep credentials out of what they write.
"""

import re
from collections import Counter

from usual_words import WORDS as USUAL

MARK = "[\u2026]"
NOTE = ("A word marked [\u2026] may be a credential, so it is not repeated here. It can change the meaning. "
        "Read it in the file before you rely on it.")
# For text in small letters.
_NAMES = (r"pass(?:wor[dt]|wd|phrase|code|key)s?|creds?\b|credentials?|secrets?(?![a-z])|(?<!design )(?<!design-)tokens?(?![a-z])|bearer"
          r"|(?:private|api|access|signing|encryption|deploy|ssh|master|licen[cs]e|account|shared|recovery|backup)[ _-]?(?:keys?|codes?)"
          r"|kennwort|wachtwoord|contrase\u00f1a|mot de passe|\bmdp\b|\bsenha|has\u0142o|l\u00f6senord|\u043f\u0430\u0440\u043e\u043b\w*"
          r"|\u5bc6\u7801|\u5bc6\u78bc|\u30d1\u30b9\u30ef\u30fc\u30c9|\ube44\ubc00\ubc88\ud638")
_ONLY = re.compile(_NAMES)
# The first line only skips quickly over letters that no name begins with.
NAME = re.compile(
    r"(?=[_abcdehklmprstw\u043f\u5bc6\u30d1\ube44])(?:" + _NAMES +
    r"|secret(?!ar)|(?<!design )(?<!design-)token|_pass\b|\bpass\b(?=\s*[:=|])|(?:\b|_)pwd?\b|\bpins?\b(?=\s*[:=|]|\s+(?:is|code|\d))"
    r"|\blog-?ins?\b\s*[:=|]|\blog(?:ged)? ?in (?:as|with)\b|\bauthorization[\"']?\s*[:=]|\bwi-?fi\b\s*[:=|]"
    r"|\b(?:mysql\w*|psql|sshpass|redis-cli|mongo\w*|docker login)\b.{0,200}\s-\w?[pa]\s*\S|\bcurl\b.{0,200}\s(?:-u|--user)\s*\S)")
_SHAPE = re.compile(r"\bwhsec_\w{10}|\bSG\.[\w-]{10}|\bnpm_\w{20}")
_WORD = re.compile(r"[^\W_]+")
_PARTS = re.compile(r"(\s+|[=:|,;]+)")
QUOTED = re.compile(r"\"(?:[^\"\\\n]|\\.){0,300}\"|'(?:[^'\\\n]|\\.){0,300}'|`[^`\n]{0,300}`")
_ODD = re.compile(r"\w[!$%^&*#?~+@]+\w")
_RUN = re.compile(r"\[\u2026\](?:\s+\[\u2026\])+")
_TAIL = re.compile(r"(?i)(?<=\w)['\u2019](?:t|s|d|m|re|ve|ll)\b")
_DATE = re.compile(r"\W*(?:19|20)\d\d(?:-\d\d){0,2}\W*")
# Well known as passwords. Right after "password:" they are not shown, however usual they are.
_WEAK = frozenset("access admin administrator default demo guest hello login master pass private public root secret server service system test user welcome".split())
_VERBS = frozenset("is are was were".split())
_STILL = frozenset("a always called currently just now simply still the".split())
_LINKS = frozenset("a all an and at each every for in of on our that the this to your".split())
_UNITS = frozenset("""attempts bytes calls characters days digits hours items kb kib letters mb mib milliseconds minutes months ms requests retries rows
seconds times tokens tries users weeks years""".split())


def _small(text):
    small = text.lower()
    return small if len(small) == len(text) else "".join(c.lower() if len(c.lower()) == 1 else c for c in text)


def places(text):
    """Where a text names a credential, or holds something that looks like a key or an address with a password in it."""
    import intake
    from delivery_checks import SECRET

    yield from (found.start() for found in NAME.finditer(_small(text)))
    for pattern in (_SHAPE, intake._KEY, intake._CREDENTIAL):
        yield from (found.start() for found in pattern.finditer(text))
    yield from (found.start() for found in SECRET.finditer(text.encode("latin-1", errors="replace")))


def near(text):
    """Whether a text speaks of a credential or seems to hold one, also when a line ends in the middle of its name."""
    return next(places(text.replace("\\\n", "  ").replace("\n", " ")), None) is not None


def names(text):
    """The words in a text that name a credential, and nothing that stands around them."""
    return sorted({found.group() for found in _ONLY.finditer(_small(text).replace("\n", " "))})


def words(text):
    return _WORD.findall(text.casefold())


class Ordinary:
    """The words that are in usual use, in English or in a project, where no credential is near."""

    def __init__(self, texts=()):
        self.used = Counter()
        for text in texts:
            self.add(text)

    def add(self, text):
        self.used.update(set(words(text)))

    def _plain(self, part, after, also):
        """Whether every word in the part is in usual use."""
        found = words(_TAIL.sub("", part))
        if len(found) > 1 and _ODD.search(part):
            return False
        if _DATE.fullmatch(part) or len(found) == 1 and found[0].isdecimal() and (len(found[0]) < 4 or after in _UNITS):
            return True
        for word in found:
            short = len(found) == 1 and len(word) < 4 and word.isalpha()
            if not (short or word in USUAL or word[:-1] in USUAL and word[-1] == "s" or word + "s" in USUAL or word in also or self.used[word] or _ONLY.fullmatch(word)
                    or word in ("pass", "key", "keys", "pin")):
                return False
        return True

    def _value(self, part):
        """Whether a part right after "password:" may be the password. More is asked of a word there."""
        found = words(part)
        return any(word in _WEAK or word not in USUAL and self.used[word] < 5 and not (word.isdecimal() and len(word) < 3) for word in found)

    def hide(self, text, also=(), only_value=False):
        """The text without what may be a credential. Nothing when too much of it would be missing to understand it.

        `also` holds words that are known to be harmless. `only_value` hides what follows "password:" or looks like a key.
        """
        parts = _PARTS.split(text)
        out, named, told, linked, before, shown, hidden = [], False, False, False, "", 0, 0
        for at, part in enumerate(parts):
            if at % 2:
                told = told or named and not part.isspace()
                out.append(part)
                continue
            if not part:
                continue
            low = _small(part).strip(".,!?()*_`\"'")
            verb = named and low in _VERBS
            number = named and low.isdecimal() and len(low) > 3
            if verb or told and low in _STILL:
                keep = True
            elif only_value:
                keep = not (told and self._value(part) or number or near(part) and not names(part) or _strange(part) and not self._plain(part, "", also))
            else:
                keep = not (told and self._value(part) or number) and self._plain(part, _small(parts[at + 2]) if at + 2 < len(parts) else "", also)
            out.append(part if keep else MARK)
            shown, hidden = shown + keep, hidden + (not keep)
            told = verb or told and low in _STILL
            both = _small(f"{before} {part}=")  # A "token lifetime" is no token, so the name has to come last.
            is_name = any(found.end() > len(before) + 1 and not _WORD.search(both, found.end()) for found in NAME.finditer(both))
            linked = not is_name and named and (linked or low in _LINKS or part[0] == "(")
            named = is_name or linked and keep and not part.endswith((".", "!", "?"))
            before = part
        if hidden * 3 > shown + hidden and not only_value:
            return None
        return _RUN.sub(MARK, "".join(out))


def _strange(part):
    """Whether letters and digits or signs are mixed as in a value that a machine made up."""
    return len(part) > 7 and bool(re.search(r"\d", part) and re.search(r"[^\W\d_]", part) or _ODD.search(part))
