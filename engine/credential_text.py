"""Keep credentials out of what the factory repeats, without guessing which sentence holds one.

Near a word such as "password", only words that the project also uses elsewhere are shown. A real value is
hardly ever one of them. A person still has to keep credentials out of what they write.
"""

import re
from collections import Counter

MARK = "[\u2026]"
NOTE = "A word marked [\u2026] may be a credential, so it is not repeated here. Read it in the file."
# For text in small letters. The first line only skips quickly over letters that no name begins with.
NAME = re.compile(
    r"(?=[_abcdehklmprstw\u043f\u5bc6\u30d1\ube44])(?:"
    r"pass(?:wor[dt]|wd|phrase|code|key)|_pass\b|\bpass\b(?=\s*[:=|])|(?:\b|_)pwd?\b|\bpin\b(?=\s*[:=|]|\s+(?:is|code)\b)"
    r"|\blogin\s*[:=|]|\blog in as\b|secret(?!ar)|(?<!design )(?<!design-)token|credential|bearer|\bauthorization[\"']?\s*[:=]"
    r"|(?:private|api|access|signing|encryption|deploy|ssh|master|licen[cs]e|account|shared)[ _-]?key"
    r"|kennwort|wachtwoord|contrase\u00f1a|mot de passe|\bmdp\b|\bsenha|has\u0142o|l\u00f6senord|\u043f\u0430\u0440\u043e\u043b"
    r"|\u5bc6\u7801|\u5bc6\u78bc|\u30d1\u30b9\u30ef\u30fc\u30c9|\ube44\ubc00\ubc88\ud638"
    r"|\b(?:mysql\w*|psql|sshpass|redis-cli|mongo\w*|docker login)\b.{0,200}\s-\w?[pa]\s*\S|\bcurl\b.{0,200}\s(?:-u|--user)\s*\S)")
_SHAPE = re.compile(r"\bwhsec_\w{10}|\bSG\.[\w-]{10}|\bnpm_\w{20}")
_WORD = re.compile(r"[^\W_]+")
_PARTS = re.compile(r"(\s+|[=:|,;]+)")
QUOTED = re.compile(r"\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'|`[^`\n]*`")
_ODD = re.compile(r"\w[!$%^&*#?~+@]+\w")
_RUN = re.compile(r"\[\u2026\](?:\s+\[\u2026\])+")
# So that a small project stays readable. Anything longer than three letters must otherwise be in use elsewhere.
_USUAL = frozenset("""about after again against also always another answer before below between both call cannot change check could does done
down each either else even every everybody everyone file first follow from have here into it's itself just keep kept last less line list long
made make many more most much must name need needs never next none nobody nothing often once only open other over page part people person
read same section should since some somebody someone something still such than that their them then there these they this those through time
today admin export key keys login pass root server under until upon used user users uses using value very want week were what when where which while whoever whole will with within
without work would write written year your not""".split())


def places(text):
    """Where a text names a credential, or holds something that looks like a key or an address with a password in it."""
    import intake
    from delivery_checks import SECRET

    yield from (found.start() for found in NAME.finditer(text.lower()))
    for pattern in (_SHAPE, intake._KEY, intake._CREDENTIAL):
        yield from (found.start() for found in pattern.finditer(text))
    yield from (found.start() for found in SECRET.finditer(text.encode("latin-1", errors="replace")))


def near(text):
    """Whether a text speaks of a credential or seems to hold one."""
    return next(places(text), None) is not None


def words(text):
    return _WORD.findall(text.casefold())


class Ordinary:
    """The words a project uses where no credential is near."""

    def __init__(self, texts=()):
        self.used = Counter()
        for text in texts:
            self.add(text)

    def add(self, text):
        self.used.update(set(words(text)))

    def _plain(self, part, told, also):
        """Whether every word in the part is in ordinary use. Right after "password:" more is asked of it."""
        found = words(part)
        if len(found) > 1 and _ODD.search(part):
            return False
        for word in found:
            short = len(word) < 3 if told else len(word) < 4
            if word in _USUAL or word in also or short and (word.isalpha() or word.isdecimal()):
                continue
            if NAME.fullmatch(word) or NAME.fullmatch(word[:-1]) or re.fullmatch(r"(?:19|20)\d\d", word) and not told:
                continue
            if self.used[word] < (5 if told else 1):
                return False
        return True

    def hide(self, text, also=()):
        """The text without what may be a credential. `also` holds words that are known to be harmless."""
        out, named, told, before = [], False, False, ""
        for at, part in enumerate(_PARTS.split(text)):
            if at % 2:
                told = told or named and not part.isspace()
                out.append(part)
                continue
            if not part:
                continue
            verb = named and part.casefold() in ("is", "are", "was")
            out.append(part if verb or self._plain(part, told, also) else MARK)
            told = verb
            named = not part.endswith((".", "!", "?")) and (named and not out[-1] == MARK or bool(NAME.search(f"{before} {part}=".lower())))
            before = part
        return _RUN.sub(MARK, "".join(out))
