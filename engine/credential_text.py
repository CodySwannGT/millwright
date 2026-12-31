"""Keep credentials out of what the factory repeats, without guessing which sentence holds one.

Near a word such as "password", only ordinary words are shown, those that the project also uses elsewhere, and plain words
in a place where a sentence names a thing and no value: "on paper", "in the drawer". A real value is hardly ever one of them.
A person still has to keep credentials out of what they write.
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
          r"|(?:door|gate|lock|padlock|safe|alarm|entry|entrance|garage)[ _-](?:codes?|combinations?)"
          r"|kennwort|wachtwoord|contrase\u00f1a|mot de passe|\bmdp\b|\bsenha|has\u0142o|l\u00f6senord|\u043f\u0430\u0440\u043e\u043b\w*"
          r"|\u5bc6\u7801|\u5bc6\u78bc|\u30d1\u30b9\u30ef\u30fc\u30c9|\ube44\ubc00\ubc88\ud638")
_ONLY = re.compile(_NAMES)
# The first line only skips quickly over letters that no name begins with.
NAME = re.compile(
    r"(?=[_abcdehklmprstw\u043f\u5bc6\u30d1\ube44])(?:" + _NAMES +
    r"|secret(?!ar)|(?<!design )(?<!design-)token|_pass\b|\bpass\b(?=\s*[:=|])|(?:\b|_)pwd?\b|\bpins?\b(?=\s*[:=|?]|\s+(?:is|for|code|\d))"
    r"|\bcombination\b(?=\s*[:=]|\s+(?:is|for)\b)|\blog-?ins?\b\s*[:=|]|\blog(?:ged)? ?in (?:as|with)\b|\bauthorization[\"']?\s*[:=]|\bwi-?fi\b\s*[:=|]"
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
_WEAK = frozenset("""access admin administrator autumn backup computer default demo family green guest hello internet login manager master money network
office operator pass password private public root secret security server service shadow spring summer support system test trust user welcome winter
monday tuesday wednesday thursday friday saturday sunday
january february march april june july august september october november december""".split())
# Of these, the ones that hardly ever describe a password. Where a value may stand they are not shown: "use shadow", "with summer".
_LONE = _WEAK - frozenset("""access admin administrator backup computer default demo internet login manager master network office operator pass password
private public root secret security server service support system test trust user""".split())
# Everyday things. They are a value only where one is given: "the password is window", but "the token window is an hour".
_NOUNS = frozenset("""bank body bridge broker camera canary card cards cart cash chain clock cloud companion desk door dots evening fence fight flag flags fleet
flight forge hand home hook hooks journey keyboard laptop laptops leaf ledger letter light midnight million mirror mission morning mount night noon orchard
orphan paper papers phone phones pilot pool race room rooms seat seed shell ship silicon stock street table tables track traffic tree trees truth tunnel
vault wall window windows winner witness yesterday""".split())
_VERBS = frozenset("is are was were".split())
_STILL = frozenset("a always called currently just now simply still the".split())
_LINKS = frozenset("a all an and at each every for in of on our that the this to your".split())
_UNITS = frozenset("""attempts bytes calls characters days digits hours items kb kib letters mb mib milliseconds minutes months ms requests retries rows
seconds times tokens tries users weeks years""".split())
# These also describe a token: "the token is server side".
_DESCRIBE = frozenset("private public security server service system".split())
# "Longest password: 128" is a rule and no password.
_MEASURES = frozenset("budget cost length lifetime limit limits longest max maximum min minimum per price shortest size".split())
# What follows these is a place or a thing: "on paper", "in the drawer", "for every scoreboard". A lone "the" says nothing: "it's the swordfish".
_PLACE = frozenset("""about above across after against along around at before behind below beside between by during each every for from in inside into near
of on onto outside over through under without""".split())
_DET = frozenset("a an another any each every her his its my our same that the their these this those your".split())
_NOT = re.compile(r"never|not|nobody|neither|nor|cannot|without|no|\w+n['\u2019]t")
# What follows is something that nobody may do: "never shout", "do not tape". After "not" alone it may be a value.
_BAN = re.compile(r"(?:(?!is |are |was |were |be |\S+['\u2019]s )\S+ )?(?:never|cannot|\w+n['\u2019]t)|(?:do|does|must|should|may|can|will|shall|could|would) not")
_PLAIN = re.compile(r"[a-z]{2,20}(?:-[a-z]{2,20})?[.,;!?)]*")
_MANY = re.compile(r"[a-z-]*[a-rtv-z]s[.,;!?)]*")
# These may say what the value is, whatever word stands before it: "it is called the swordfish", "use the swordfish for the password".
_TELLS = re.compile(r"\b(?:called|named|spell(?:s|ed|t)|reads|equals?|means|make(?!\s+sure)|pick|choose|select|swap|exchange|trade)\b|\bas\b.{0,60}?(?:" + _NAMES
                    + r")|\b(?:us(?:e|es|ing)|try|take)\b.*?\bfor\b.{0,60}?(?:" + _NAMES
                    + r")|\b(?:is|was|are|were)\s+(?:(?:our|my|your|the|their|his|her|its|a|an)\s+(?:\S+\s+)?(?:" + _NAMES + r")|never\b|not\b)")
# After these, "to" and "with" bring the value, in a ban too: "never change it to the swordfish", "never log in with it".
_SETS = re.compile(r"\b(?:sets?|setting|chang\w+|resets?|replac\w+|switch\w*|updat\w+|turn\w*|log(?:ged)?|sign(?:ed)?|defaults?)\b")
_BRINGS = frozenset("to with into by".split())
# A value may come right after these.
_GIVES = frozenset("is are was were it's that's be became become becomes use uses using try say says type types enter enters with like".split())
# The answer to such a question is the credential itself.
_ASKED = re.compile(r"\b(?:what|which)\b[^.?!]{0,200}?(?:" + _NAMES + r"|\bpins?)\s*(?:\?|\b(?:is|are|do|does|did|should|will|can|must|for|on|in|at|to|of)\b)")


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


def joined(text):
    """The text with the lines of each command in one, and every character where it was."""
    return text.replace("\\\r\n", "   ").replace("\\\n", "  ")


def near(text):
    """Whether a text speaks of a credential or seems to hold one, also when a line ends in the middle of its name."""
    return next(places(joined(text).replace("\n", " ")), None) is not None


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

    @staticmethod
    def _lone(low, parts, at, lost, said):
        """Whether a word such as "summer" or "window" stands where the value may be: right after the name or a word that gives it."""
        if low not in _LONE and low not in _NOUNS:
            return False
        back = [_small(part).strip(".,!?()*_`\"'") for part in parts[max(0, at - 12):at:2] if words(part)]
        while back and back[-1] in _DET | _STILL:
            back.pop()
        last = back[-1] if back else ""
        named = low in _LONE and bool(back) and any(not _WORD.search(text, found.end()) for text in [_small(" ".join(back[-3:]) + "=")] for found in NAME.finditer(text))
        to = last in ("to", "into") and (_SETS.search(said) or _NOT.search(said)) and (len(back) < 2 or back[-2] not in _LONE)
        just = re.sub(r"(?:\s+(?:an?|the|my|our|your))?\s*$", "", _small("".join(parts[max(0, at - 6):at])))
        mark = just.endswith((":", "=", "|", "-", "?")) and NAME.search(f"{said} {just}=")
        return bool(lost or named or to or mark or last in _GIVES)

    def _value(self, part, weak=True, short=0):
        """Whether a part right after "password:" may be the password. More is asked of a word there."""
        found = [word for word in words(part) if len(word) >= short or not word.isalpha()]
        return any(weak and word in _WEAK or word not in USUAL and self.used[word] < 5 and not (word.isdecimal() and len(word) < 3) for word in found)

    @staticmethod
    def _things(parts):
        """Where a sentence names a thing or a place in plain small letters, and where it may say what the value is."""
        found, telling, start = set(), set(), 0
        for end in range(0, len(parts), 2):
            if end + 2 < len(parts) and not parts[end].endswith((".", "!", "?")):
                continue
            sentence = _small("".join(parts[start:end + 1]))
            banned = shut = False
            prior, before, sets = "", "", _SETS.search(sentence)
            if _TELLS.search(sentence):
                telling.update(range(start, end + 1, 2))
            for at in range(start, end + 1 if start not in telling else start, 2):
                lead = prior if before in _DET and prior else before
                many = _MANY.fullmatch(parts[at])
                names_it = (lead in _PLACE or before in _PLACE or banned and many and lead in ("to", "with")
                            or before in ("and", "or", "nor") and at - 4 in found and (many or not banned)
                            or (prior or at == start + 2) and bool(_BAN.fullmatch(f"{prior} {before}".strip())))
                if names_it and not shut and parts[at - 1].isspace() and _PLAIN.fullmatch(parts[at]):
                    found.add(at)
                prior, before = before, _small(parts[at])
                shut = shut or bool(sets) and before in _BRINGS
                banned = banned or bool(_NOT.fullmatch(before))
            start = end + 2
        return found, telling

    def hide(self, text, also=(), only_value=False):
        """The text without what may be a credential. Nothing when too much of it would be missing to understand it.

        `also` holds words that are known to be harmless. `only_value` hides what follows "password:" or looks like a key.
        """
        parts = _PARTS.split(text)
        out, named, told, linked, before, shown, hidden = [], False, False, False, "", 0, 0
        measured = gauge = answer = gone = fresh = listed = False
        said, (things, telling), lost = "", self._things(parts), False
        for at, part in enumerate(parts):
            if at % 2:
                told, listed = told or named and not part.isspace(), listed or gone and "," in part
                out.append(part)
                continue
            if not part:
                continue
            low = _small(part).strip(".,!?()*_`\"'")
            after = _small(parts[at + 2]).strip(".,!?()") if at + 2 < len(parts) else ""
            verb = named and low in _VERBS
            digits = low.replace(".", "").isdecimal()
            counted = digits and (measured or after in _UNITS)
            number = named and digits and len(low) > 3 and not counted
            # Each part of an answer may be the value, but not the name of its field, or the reason after it.
            colon = at + 1 < len(parts) and parts[at + 1].startswith(":")
            answer = answer and not (colon and low in ("why", "from"))
            slash = gone and low == "/"
            ends = not only_value or low not in _DESCRIBE or not words(after) or part[-1] in ".,;!?" or not parts[at + 1].isspace()
            value = not counted and (told and self._value(part, ends) or (listed or answer) and not colon and self._value(part, ends, 4))
            if verb or slash or told and low in _STILL:
                keep = True
            elif only_value:
                keep = not (value or number or near(part) and not names(part) or _strange(part) and not self._plain(part, "", also))
            else:
                keep = counted or not (value or number or self._lone(low, parts, at, (fresh if low in _NOUNS else lost) or at in telling, said)) and (
                    self._plain(part, after, also) or at in things and not lost)
            out.append(part if keep else MARK)
            shown, hidden = shown + keep, hidden + (not keep)
            told = verb or slash or told and low in _STILL
            gone, listed = not keep, False
            fresh = gone or fresh and low in _DET
            lost = (lost or gone) and not part.endswith((".", "!", "?"))  # After a value the rest of it may follow.
            said = f"{said} {_small(part)}"[-300:]
            if part.endswith("?"):
                answer = bool(_ASKED.search(said))
            if part.endswith((".", "!", "?")):
                said = ""
            both = _small(f"{before} {part}=")  # A "token lifetime" is no token, so the name has to come last.
            is_name = any(found.end() > len(before) + 1 and not _WORD.search(both, found.end()) for found in NAME.finditer(both))
            linked = not is_name and named and (linked or low in _LINKS or part[0] == "(")
            # Only a measure right before the name says that a number after it is a limit.
            measured = gauge if is_name else measured and part[-1] not in ".;!?"
            gauge = not _MEASURES.isdisjoint(words(part)) or gauge and low in _LINKS
            named = is_name or linked and keep and not part.endswith((".", "!", "?"))
            before = part
        if hidden * 3 > shown + hidden and not only_value:
            return None
        return _RUN.sub(MARK, "".join(out))


def _strange(part):
    """Whether letters and digits or signs are mixed as in a value that a machine made up."""
    return len(part) > 7 and bool(re.search(r"\d", part) and re.search(r"[^\W\d_]", part) or _ODD.search(part))
