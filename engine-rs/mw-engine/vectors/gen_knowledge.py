"""Record vectors for `knowledge`'s pure helpers (words, source_kind, page_text, conforms).

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_knowledge.py
Owned operations are proven by engine-rs/shadow/knowledge; these cover the helpers other modules
call and the text rules the shadow fixtures cannot reach exhaustively.
"""
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "engine"))
from core import Error  # noqa: E402
import knowledge  # noqa: E402


def outcome(fn, *args):
    try:
        return {"ok": fn(*args)}
    except Error as e:
        return {"error": e.code, "message": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


rng = random.Random(234)
cases = []
alphabet = ["a", "B", "_", "-", " ", "1", "ß", "ﬃ", "Σ", "ς", "İ", "K", "\u0301", "é", "٣", "\t", "\n",
            "Ǆ", "ǅ", "ﬆ", "ŉ", "ΐ", "/", ".", "\U0001d400", "中", "ǰ", "ẞ", "'", '"', "\\"]
values = ["", "Order_Total", "basket-item", "STRASSE ﬃ ünïcode", "a__b", "x1y2", "ΣΑΣ ς",
          [1, "Order", {"b": "Customer", "a": None}], {"z": 1.5, "a": [True, False]}, 7, 1e16, -0.0,
          None, True, ["a\nb", "c\"d", "é"], {"ü": "Ü"}, 12345678901234567]
for _ in range(300):
    values.append("".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 12))))
for v in values:
    cases.append({"fn": "words", "args": [v], "expect": outcome(knowledge.words, v)})

paths = ["package.json", "PACKAGE.JSON", "a/Gemfile", "yarn.lock", "x/package-lock.json", "go.mod",
         "db/migrations/1.py", "Migrations/x", "schema.SQL", "api.graphql", "a.prisma", "x.proto",
         "README.md", "docs/a.rst", "a.adoc", ".github/workflows/ci.yml", ".circleci/config.yml",
         "Jenkinsfile", ".gitlab-ci.yml", "src/main.py", "a.", ".md", "x/.md", "a..md", "dockerfile",
         "Dockerfile.dev", "requirements.txt", "composer.json", "pom.xml", "cargo.toml",
         "pyproject.toml", "a/b/c.md.txt", "ÄNDERUNG.MD", "x/İ.md", "lib/.lock", "a//b/.github/c",
         "./x/README.md", "", "migrations", "a.b.sql"]
for p in paths:
    cases.append({"fn": "source_kind", "args": [p], "expect": outcome(knowledge.source_kind, p)})

pages = [
    ("term", {"id": "order", "project": "demo", "meaning": "A customer order", "z": [1, 2.5, None]}),
    ("prd", {"id": "p1", "problem": "Lost ünïcode", "nested": {"b": 1, "a": {"y": [], "x": {}}}}),
    ("claim", {"id": "c1", "value": 30}),
    ("term", {"id": "x", "meaning": 5}),
    ("term", {"meaning": "no id"}),
    ("term", {"id": 5, "meaning": "m"}),
    ("decision", {"id": "d", "problem": "p", "meaning": "wins"}),
]
for kind, obj in pages:
    cases.append({"fn": "page_text", "args": [kind, obj], "expect": outcome(knowledge.page_text, kind, obj)})

prd = {"project": "demo", "rev": 2, "scope": ["app/**", "web/*.html"], "requirements": ["r1", "r2"],
       "exclusions": ["e1"]}
tickets = [
    {"project": "demo", "prd_revision": 2, "scope": ["app/x.py"], "requirements": ["r1"], "exclusions": ["e1"]},
    {"project": "demo", "prd_revision": 2, "scope": ["app/x.py"], "requirements": ["r1"]},
    {"project": "demo", "prd_revision": 1, "scope": ["app/x.py"], "exclusions": ["e1"]},
    {"project": "other", "prd_revision": 2, "scope": ["app/x.py"], "exclusions": ["e1"]},
    {"project": "demo", "prd_revision": 2, "scope": ["lib/x.py"], "exclusions": ["e1"]},
    {"project": "demo", "prd_revision": 2, "scope": ["web/a.html"], "requirements": ["r3"], "exclusions": ["e1"]},
    {"project": "demo", "prd_revision": 2.0, "scope": ["app/**"], "requirements": "r1", "exclusions": "e1"},
    {"project": "demo", "prd_revision": 2, "scope": ["app/**"], "requirements": [["r1"]], "exclusions": ["e1"]},
    {"project": "demo", "prd_revision": 2, "requirements": ["r1"]},
    {"prd_revision": 2},
]
for t in tickets:
    cases.append({"fn": "conforms", "args": [t, prd], "expect": outcome(knowledge.conforms, t, prd)})
cases.append({"fn": "conforms", "args": [tickets[0], dict(prd, exclusions=None)],
              "expect": outcome(knowledge.conforms, tickets[0], dict(prd, exclusions=None))})

(HERE / "knowledge.json").write_text(
    "[\n" + ",\n".join(json.dumps(c, ensure_ascii=False, separators=(",", ":")) for c in cases) + "\n]\n")
print(len(cases), "cases")
