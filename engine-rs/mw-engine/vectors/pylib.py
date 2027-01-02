"""Vectors for src/pylib: tomllib validity and str case mapping, recorded from this Python."""

import random
import tomllib

import corpus

FULL = r'''# full
title = "x"
[owner]
name = 'Tom'
dob = 1979-05-27T07:32:00-08:00
local = 1979-05-27T07:32:00
date = 1979-05-27
time = 00:32:00.999999
[database]
ports = [ 8000, 8001, 8002 ]
data = [ ["delta", "phi"], [3.14] ]
temp_targets = { cpu = 79.5, case = 72.0 }
[[products]]
name = "Hammer"
sku = 738594937
[[products]]
[[products.colors]]
c = 0xDEADBEEF
o = 0o755
b = 0b1101
f = 6.626e-34
s = +inf
n = -nan
big = 99999999999999999999999999
ml = """
Roses \
  are red"""
lit = """\t\u00e9\\"""
raw = """x""""
lit2 = SQ3
raw \n SQ3
a.b."c d".e = true
'''.replace("SQ3", "'" * 3)

SAMPLES = [corpus.PYPROJECT, FULL]

CASES = [
    "", "a=1", "a = 1 # c", "a = 1\r\nb = 2", "a = 1\rb = 2", "\ufeffa = 1", 'a = "\\u00e9"', 'a = "\\U0001F600"',
    'a = "\\ud800"', 'a = "\\U00110000"', 'a = "\\x41"', 'a = "\\e"', "a = 1979-05-27 07:32:00",
    "a = 1979-05-27t07:32:00z", "a = 2000-02-29", "a = 1900-02-29", "a = 2023-04-31", "a = 9999-12-31",
    "a = 10000-01-01", "a = 0000-01-01", "a = 24:00:00", "a = 23:59:60", "a = 07:32",
    "a = 1979-05-27T07:32:00.1234567", "a = 1979-05-27T07:32:00+24:00", "a = 1_000", "a = 1__000", "a = _1",
    "a = 1_", "a = 0x", "a = 0X1", "a = 1e", "a = 1.", "a = .1", "a = 1.e1", "a = -0", "a = +0x1", "a = 1E+0_1",
    "a = inf", "a = infinity", "a = nan1", "a = true1", "a = tru", "a = [1,]", "a = [,]", "a = [\n1,\n# c\n2,\n]",
    "a = {}", "a = { }", "a = {b = 1,}", "a = {\nb = 1}", "a = {a=1, a=2}", "a = {a.b=1, a.c=2}",
    "a = {a.b=1, a={}}", "a = {b = [1]}\n[a.c]", "[a]\nb = 1\n[a.b]", "[a.b]\n[a]", "[a]\n[a.b]\n[a]",
    "[[a]]\n[a]", "[a]\n[[a]]", "[[a]]\n[[a.b]]\n[a.b.c]", "a.b = 1\n[a.b.c]", "[a]\nb.c = 1\n[a.b]",
    "[a]\nb.c = 1\n[a.b.d]", "a = [{}]\n[[a]]", "a = []\n[[a]]", "[ a . b ]", "[a.b ]\n", "[[ a ]]", "[[a] ]",
    '[""]', "'' = 1", '"a\nb" = 1', "a b = 1", "a = 1 b = 2", "a =", "= 1", 'a = """"""""', "a = '''''''",
    'a = """a""""""', "a = 'x\ty'", "a = 'x\x7fy'", 'a = """\\  \n  b"""', 'a = """\\  x"""', "# \x01", "# \t ok",
    "a = 1 #\x7f", "[a] # c", "[a] x", "a = 0" + "1" * 4300, "a = " + "1" * 4300, "a = " + "1" * 4301,
    "a = 1" + "_1" * 4299, "a = 1" + "_1" * 4300, "a = " + "9" * 5000 + ".0", "a = 0x" + "f" * 5000,
    "a = -" + "1" * 4301, "a = " + "[" * 300 + "]" * 300, "a = " + "{b=" * 200 + "1" + "}" * 200,
    "\u00e9 = 1", 'a = "\u00e9"', "a.\"b\".'c' = 1\na.b.d = 2", "a = 1\n\n\n[b]\n\n", "  \t  ", "\n\n",
]


def valid(text):
    try:
        tomllib.loads(text)
        return True
    except Exception:
        return False


def toml_vectors():
    cases = [dict(text=t, valid=valid(t)) for t in CASES + SAMPLES]
    rng = random.Random(3)
    alphabet = list("[]{}=,.\"'#\n \t_+-:eE0x9TZ\\") + ['"""', "'''", "inf", "1979-05-27", "07:32:00", "a.b"]
    for _ in range(1000):
        chars = list(rng.choice(SAMPLES))
        for _ in range(rng.randint(1, 4)):
            i = rng.randrange(len(chars) + 1)
            if rng.random() < 0.5:
                chars.insert(i, rng.choice(alphabet))
            elif chars:
                del chars[min(i, len(chars) - 1)]
        text = "".join(chars)
        cases.append(dict(text=text, valid=valid(text)))
    return cases


def text_vectors():
    lower, upper = [], []
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        c = chr(cp)
        if c.lower() != c:
            lower.append([cp, c.lower()])
        if c.upper() != c:
            upper.append([cp, c.upper()])
    strings = []
    for s in ["\u03a3", "A\u03a3", "A\u03a3 b", "A\u03a3a", "\u0391\u03a3\u0391\u03a3.", "\u0130x", "hello wORLD",
              "\u01c5x \u1f88y", "x1y \u00dfa", "a\u0301b c'd", "\u0345\u03a3", "A\u03a3\u0301", "a.\u03a3."]:
        strings.append([s, s.title(), s.lower(), s.upper()])
    return dict(lower=lower, upper=upper, strings=strings)
