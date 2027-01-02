"""Record vectors for intake's text rules, spreadsheet handling and words (issue #234).

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_intake.py
Synthetic inputs only. Writes vectors/intake.json. The operations themselves are proven by
engine-rs/shadow/intake; these cover the patterns and helpers exhaustively.
"""

import csv
import io
import os
import random
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "engine"))
sys.path.insert(0, str(HERE))

from gen import outcome, write  # noqa: E402
import intake  # noqa: E402
import intake_words as words  # noqa: E402

rng = random.Random(250)
cases = []


def add(fn, args, call):
    cases.append({"fn": fn, "args": args, "expect": outcome(call, *args)})


ANSWERS = [
    "", " ", "Nobody knows", "nobody knows.", "No one here knows, sorry", "no-one knows yet!", "NOBODY KNOWS any more",
    "nobody knows for certain", "Nobody knows but Sam", "nobody really knows", "I don't know", "I dont know.",
    "i do not know", "We don't really know, ask Ops", "I'm not sure", "not sure, check with the data team",
    "I’m not sure", "we’ve no idea", "No clue", "idk", "dunno", "I don't know of any", "I don't know but it is 5",
    "unknown", "TBD", "tbc", "to do", "todo", "n/a", "N/A", "na", "?", "...", "-", "—", "–", "??!", "check",
    "checking", "I'll check", "we will check", "will check, sorry", "let me check.", "Ask Bob", "please ask the team",
    "check with Ana", "talk to our lead", "speak to the ops team.", "Bob knows", "only Bob knows", "only ops know",
    "the platform team would know", "Ana might know.", "Our lead may know", "No one but Sam knows",
    "nobody knows except Ana", "Yes", "Use Postgres 16.", "The deploy runs from main at 5pm UTC.",
    "Bob knows the answer: it is 42", "I don't know yet, the vendor decides", "not sure.\nreally",
    "I know", "I don't knowledge", "we don’t know", "Nobody’s sure", "Can't say",
]
WORDS = ["nobody", "knows", "I", "don't", "know", "ask", "check", "sorry", "not", "sure", "but", "the", "team", "Bob",
         "?", ".", ",", "!", " ", "—", "n/a", "only", "would", "we'll", "tbd", "’", "no", "one", "idea", "yet"]
for _ in range(500):
    ANSWERS.append(" ".join(rng.choice(WORDS) for _ in range(rng.randrange(1, 7))))
for text in ANSWERS:
    add("unknown", [text], lambda t: bool(intake.UNKNOWN.fullmatch(t)))
    add("no_answer", [text], lambda t: bool(intake._NO_ANSWER.fullmatch(t)))

PROSE = [
    "The password is kept in 1Password under Ops.", "password: hunter2abc", "Password = 'S3cretValue'",
    "api key: AKIAabc123def", "API_KEY=abc123xyz", "token is abcdef1", "token is abcdef", "secret: vault:kv/app",  # gitleaks:allow synthetic inputs
    "the signing key is in arn:aws:kms:1", "access key = ${ACCESS_KEY}", "pwd: <redacted>", "token: sha256-abc",
    "password for the admin user is Passw0rd!", "secret is base64-encoded", "password: at-rest-key1",
    "token = getToken(1)", "password is config/secrets/prod.yml", "token: 12-month", "token: 12-month-x9",
    "postgres://user:pa55word@db/app", "postgres://user:password@db", "https://user:${PASS}@host",
    "redis://:x@cache", "Authorization: Bearer abcdefghijklmnop1234", "bearer abc", "sk_test_abcdefghijk1",  # gitleaks:allow synthetic inputs
    "eyJhbGciOiJIUzI1.eyJzdWIiOiIx", "ghp_" + "a" * 36, "AKIA" + "IOSFODNN7EXAMPLE", "xoxb-1234567890-abc",
    "github_pat_" + "x" * 22, "glpat-abcdefghijklmnop", "AIza" + "b" * 31, "rk_live_abcdefghij",  # gitleaks:allow synthetic inputs
    "-----BEGIN " + "RSA PRIVATE KEY", "-----BEGIN PRIVATE KEY", "plain text", "", "   ", "a\0b", "tab\there",
    "bell\x07", "del\x7f", "c1\x85", "rtl\u202etext", "iso\u2066x", "tag\U000e0041", "zero\u200bwidth",
    "nl\nok", "cr\rok", "é" * 10, "x" * 1000, "x" * 1001, "é" * 500, "é" * 501, 5, None, ["a"],
    "the token for staging is abc1234", "TOKEN for prod deploys: QWERTY99", "password is hmac-based", "pwd=ed25519",
    "secret: aes-256", "passcode: rsa-2048", "Passphrase is 1234-abcd", "the private key = /keys/a.pem",
    "token: https://vault/x", "password:\"quoted99value\"", "password `abc12345`", "password** = abcd1234",
]
CHARS = ["a", "Z", "1", " ", ":", "=", "'", '"', "`", "*", "/", "-", "_", ".", "@", "password", "token", "key",
         "api", "secret", "is", "://", "bearer", "\x00", "\x01", "\u202e", "é", "\n", "$", "{", "<", "("]
for _ in range(400):
    PROSE.append("".join(rng.choice(CHARS) for _ in range(rng.randrange(0, 12))))
for text in PROSE:
    add("plain", [text, 1000, "invalid_intake"], intake._plain)
    add("prose", [text, 1000, "invalid_intake"], intake._prose)
add("plain", ["x" * 10, 9, "bad"], intake._plain)
add("prose", ["é" * 5, 9, "bad"], intake._prose)

for value in ["=SUM(A1)", "+1", "-x", "@me", "\tx", "\rx", "x=1", "", "'", "plain"]:
    add("cell", [value], intake._cell)


def csv_write(rows):
    stream = io.StringIO()
    writer = csv.writer(stream)
    for row in rows:
        writer.writerow(row)
    return stream.getvalue()


for rows in [[["a", "b"]], [["a,b", 'c"d', "e\nf", "g\rh", " i ", ""]], [["", ""]], [["é", "x;y", "z\tw"]]]:
    add("csv_write", [rows], csv_write)

HEAD = ",".join(intake.COLUMNS)


def sheet_rows(data_hex):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "sheet.csv")
        with open(path, "wb") as f:
            f.write(bytes.fromhex(data_hex))
        return list(intake._rows(path))


SHEETS = [
    "", HEAD, HEAD + "\r\n", "\ufeff" + HEAD + "\r\nq1,3h,high,Ask?,,,,,Yes,Ana\r\n",
    HEAD + "\nq1,3h,high,,,,,,Yes,Ana\nq2,1m,LOW,,,,,,,Bob\nq3,2l,low,,,,,,,\n,1h,,,,,,,x,y\n",
    HEAD + "\nq1,3h,medium,,,,,,,Ana\nq2,x,medium,,,,,,,\nq3,1234567890h,h,,,,,,ans,\nq4,7m,m,,,,,,,\n",
    HEAD.replace(",", ";") + "\nq1;1h;high;;;;;;\"a;b\";Ana\n",
    HEAD.replace(",", "\t") + "\nq1\t1h\thigh\t\t\t\t\t\tok\tAna\n",
    "Id,Version,How much it matters,Your answer (or: nobody knows),Answered by\nq1,1h,low,\"multi\nline\",Ana\n",
    "Answered by,Your answer (or: nobody knows),How much it matters,Version,Id\nAna,yes,,2m,q9\n",
    HEAD + "\nq1,1h,high,,,,,,\"unterminated\n",
    HEAD + "\nq1,1h,high,,,,,,\"x\"y,Ana\n",
    HEAD + "\nq1,1h,\"\",,,,,,  spaced  ,  Ana  \n\n\nq2,2l,,,,,,,,\r",
    HEAD + "\r\nq1,1h,high,,,,,,a\"b,Ana\r\nq2,1h,high\rq3,1h,,,,,,,z,Y\r\n",
    "Id,Version\nq1,1h\n", "x\0y\n" + HEAD, HEAD + "\nq1,1h,high,,,,,,\"a\"\"b\"\"\",Ana",
    "a\"b,\"c\"\r\n\"d\r\ne\"," + HEAD + "\n",
]
for text in SHEETS:
    add("sheet_rows", [text.encode().hex()], sheet_rows)
add("sheet_rows", ["ff" + HEAD.encode().hex()], sheet_rows)
add("sheet_rows", [(HEAD + "\nq1,1h,high,,,,,,").encode().hex() + "61" * 131073 + "0a"], sheet_rows)

for value, limit, required, optional in [
    ([], 2, ["a"], []), ([{"a": 1}], 2, ["a"], ["b"]), ([{"a": 1, "c": 2}], 2, ["a"], ["b"]), ([{}], 2, ["a"], []),
    ([1], 2, ["a", "b"], ["c", "d"]), ({"a": 1}, 2, ["a"], []), ([{"a": 1}] * 3, 2, ["a"], []), (None, 2, ["a"], []),
]:
    add("items", [value, limit, required, optional, "invalid_intake"], intake._items)

P = {"mirrors": {"app": "/m/app", "docs": "/m/docs"}, "branch": "main", "id": "demo",
     "policy": {"omit_private": {"app/secret.md": True}}, "preserved_assets": {"app": ["keep.md"]}}
for row in [
    {"repo": "app", "path": "README.md"}, {"repo": "app", "path": "docs/A.MDC"}, {"repo": "app", "path": "a.txt"},
    {"repo": "web", "path": "a.md"}, {"repo": 1, "path": "a.md"}, {"repo": "app", "path": 5},
    {"repo": "app", "path": "../a.md"}, {"repo": "app", "path": "a//b.md"}, {"repo": "app", "path": ".git/a.md"},
    {"repo": "app", "path": "a\\b.md"}, {"repo": "app", "path": "tab\t.md"}, {"repo": "app", "path": "é" * 101 + ".md"},
    {"repo": "app", "path": "a/" * 150 + "b.md"}, {"repo": "app", "path": "secret.md"}, {"repo": "app", "path": "keep.md"},
    {"repo": "app", "path": ".env.md"}, {"repo": "app", "path": "x/id_rsa/a.md"}, {"repo": "app", "path": "./a.md"},
    {"repo": "app", "path": "a.md/"}, {"repo": "docs", "path": "keep.md"},
]:
    add("page", [P, row], intake._page)

QUESTIONS = [
    dict(key="q1", state="answered", answer="Use Postgres", by="Ana", ask="Which database?", guess="MySQL",
         importance="high", version=2),
    dict(key="q2", state="open", answer="Maybe  later\n now", by="Bob", ask="When  do we\tship?", reopen="new\nfacts",
         importance="medium", version=1),
    dict(key="q3", state="open", ask="Who owns   billing?", importance="low", version=1, guess=None),
    dict(key="q4", state="nobody_knows", answer="nobody knows", by="Cy", ask="Why?", importance="low", version=1),
    dict(key="q5", state="withdrawn", answer="x", by="D", ask="Gone?", importance="low", version=3, why="moot"),
    dict(key="q6", state="open", answer="It runs nightly", by="E", ask="When does it run?", importance="high",
         version=4),
]
for q in QUESTIONS + [dict(state="open"), dict(answer=5, state="open"), dict(answer="", state="x")]:
    add("told", [q], intake.told)
    add("public_question", [q], intake._public_question)

TASK = {"id": "t1", "ask": "  Fix the  login bug.\n\nIt fails.  ", "repo": "app"}
for asked, left_out, others in [
    ([], [], False), (QUESTIONS, ["b", "a  b", "é"], True), (QUESTIONS[:2], ["x%d" % i for i in range(25)], False),
]:
    add("words.packet", [TASK, asked, left_out, others], words.packet)
add("words.packet", [{"id": "t", "ask": 5}, [], [], False], words.packet)
add("words.packet", [TASK, [dict(key="k", state="open", answer="a", by=None, ask="?")], [], False], words.packet)
for asked in ([], QUESTIONS, QUESTIONS[3:]):
    add("words.judge", [asked], words.judge)
for p, asked, kept in [
    (P, [], []), (dict(P, mirrors={"b": "/x y/b", "a": "/it's/a"}, branch="feat/x y"), QUESTIONS, ["app/a.md", "b.md"]),
    (P, QUESTIONS[1:3], []),
]:
    add("words.fix", [p, asked, kept], words.fix)
# Where the project's past is (intake_past.view): addresses, issue lists, changes shown of all named, unreadable
# histories, and whether "elsewhere" was asked.
PAST = dict(repositories=[dict(repo="app", address="https://github.com/o/app"), dict(repo="lib")],
            issues=[dict(provider="github", where="  o/app\n issues ")], changes=[{"x": 1}], named=4, unreadable=["lib"])
for before, asked in [
    (PAST, []), (PAST, [dict(QUESTIONS[0], key="elsewhere")]), (dict(PAST, changes=[{"x": 1}], named=1), QUESTIONS),
    (dict(repositories=[], issues=[], changes=[], named=0), []), (None, []), ({}, []),
]:
    add("words.fix", [P, asked, [], before], words.fix)
for name in sorted(words.STEPS):
    add("words.step", [name], lambda n: words.STEPS[n])
for name in ("TRY", "REPAIR", "GRADE", "LIMITS", "CREDENTIAL", "WORKER"):
    add("words.const", [name], lambda n: getattr(words, n))

ROUND = dict(id="r1", rev=3, number=1, state="graded", began=100, new_work=["t1"], claimed_ready=True,
             files=["a/b.md"], grade=dict(clean=False, results=[dict(task="t1", result="done", wrong=[1, 2])]))
for r in [ROUND, dict(ROUND, grade=None), {k: v for k, v in ROUND.items() if k not in ("grade", "files")},
          dict(ROUND, new_work=5)]:
    add("summary", [r], intake._summary)


def streak(rows, joined):
    return intake._streak(rows, joined)


def verdict(rows, asked, joined):
    return list(intake._verdict(rows, asked, joined))


# A clean round names the repositories it read. One without pins cannot say.
GOOD = dict(grade=dict(clean=True), state="finished", heard={"q6": None}, pins={"app": "a" * 40})
BOTH = dict(GOOD, pins={"app": "a" * 40, "api": "b" * 40})
UNPINNED = {k: v for k, v in GOOD.items() if k != "pins"}
BAD = dict(grade=dict(clean=False), state="finished", heard={})
for rows in [[], [GOOD], [GOOD, GOOD], [BAD, GOOD, GOOD], [GOOD, BAD], [GOOD, dict(attempts=[1], state="finished"), GOOD],
             [GOOD, GOOD, dict(attempts=[1], state="tried")], [GOOD, GOOD, dict(state="abandoned")], [UNPINNED]]:
    add("streak", [rows, []], streak)
# A repository that joined the project later: only rounds that read it count.
for rows, joined in [([GOOD, GOOD], ["api"]), ([GOOD, BOTH], ["api"]), ([BOTH, BOTH], ["api"]),
                     ([BOTH, GOOD, BOTH], ["api", "app"]), ([BOTH], ["web"])]:
    add("streak", [rows, joined], streak)
weighted = [dict(q, weight=q["importance"]) for q in QUESTIONS]
for rows, asked, joined in [([GOOD, GOOD], [], []), ([GOOD, GOOD], weighted, []), ([GOOD, GOOD], weighted[2:4], []),
                            ([GOOD, GOOD], [dict(weighted[5], state="answered")], []), ([], weighted[:1], []),
                            ([BOTH, BOTH], [], ["api"]), ([GOOD, BOTH], [], ["api"])]:
    add("verdict", [rows, asked, joined], verdict)

for data, like in [("", "a" * 40), ("68656c6c6f", "a" * 40), ("68656c6c6f", "a" * 64), ("00ff", "b" * 39)]:
    add("oid", [data, like], lambda d, l: intake._oid(bytes.fromhex(d), l))

write("intake", cases)
print(f"intake.json: {len(cases)} cases")
