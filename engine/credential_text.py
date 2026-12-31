"""Whether a text may hold a credential, or names one. A person still has to keep credentials out of what they write."""

import re

_NAME = re.compile(
    r"(?i)pass(?:wor[dt]|wd|phrase|code)|\bpwd\b|secret(?!ar)|(?<!design )(?<!design-)token|credential|bearer"
    r"|(?:private|api|access|signing|encryption|deploy|ssh|master|licen[cs]e)[ _-]?key"
    r"|wachtwoord|contrase\u00f1a|mot de passe|\bsenha|\u043f\u0430\u0440\u043e\u043b|\u5bc6\u7801|\u5bc6\u78bc|\u30d1\u30b9\u30ef\u30fc\u30c9|\ube44\ubc00\ubc88\ud638")
_GIVEN = re.compile(r"(?:%s)[^.:=\n]{0,60}(?:[:=]|\b(?:is|are|was)\b)[\s\"'`*_]*(?:[^\s\"'`]{6}|\d{4})" % _NAME.pattern[4:], re.I)
# "Credential gateway" is about a gateway. "Admin password" and "Tokens for guests" are about the thing itself.
_TOPIC = re.compile(r"(?i)\b(?:credential|secret|token)s?[ -](?!(?:for|of|to|in|on|at|by|with|from|and|or)\b)[^\W\d_]{3,}")
_HEADER = re.compile(r"(?i)\bauthorization[\"']?\s*[:=]\s*\S")


def names(text):
    """The words in a text that name a credential, such as `password`. Never anything that stands around them."""
    return sorted({found.lower() for found in _NAME.findall(text)})


def topic(title):
    """Whether a heading only speaks of something that has to do with credentials."""
    return bool(names(title)) and not names(_TOPIC.sub(" ", title)) and not shaped(title)


def shaped(text):
    """Whether something in the text looks like a key or an address with a password in it."""
    import intake
    from delivery_checks import SECRET

    return bool(SECRET.search(text.encode(errors="replace")) or intake._KEY.search(text) or intake._CREDENTIAL.search(text)
                or _HEADER.search(text))


def given(text):
    """Whether a recorded fact seems to say what a password is, and not only what holds for passwords."""
    return bool(shaped(text) or _GIVEN.search(text))
