"""Record test vectors from the Python reference modules for the Rust ports.

Run from engine-rs/mw-engine: python3 -I -B vectors/generate.py
All inputs are synthetic (corpus.py, pylib.py). Each module's test in src/ reads its file here and
compares the Rust result with `expected` (canonical JSON). quality_packs vectors run the real
analyzers, so ruby cases are skipped where Ruby is absent and the interpreter version is masked.
"""

import copy
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "engine"))
sys.path.insert(0, str(HERE))

import corpus  # noqa: E402
import pylib  # noqa: E402
import guidance_facts  # noqa: E402
import guidance_patterns  # noqa: E402
import quality_inventory  # noqa: E402
import quality_learning  # noqa: E402
import quality_packs  # noqa: E402
from core import Error  # noqa: E402

H = "a" * 64
E = "b" * 64


def spec(**kw):
    base = dict(rule="py.syntax", protected=False, revision=3, policy=H, evaluator=E)
    base.update(kw)
    return base


def row(case, phase, rev, **kw):
    base = dict(case=case, phase=phase, revision=rev, policy=H, evaluator=E, findings=[], seconds=1, full_seconds=2.5)
    base.update(kw)
    return base


def finding(path="a.py", line=1, rule="py.syntax"):
    return dict(rule=rule, path=path, line=line)


def rev(n):
    return ("%040x" % n)


def learning():
    out = []

    def obs(name, s, r):
        try:
            expected = dict(ok=quality_learning.observe(s, r))
        except ValueError as exc:
            expected = dict(raised="ValueError", message=str(exc))
        out.append(dict(name=name, fn="observe", args=dict(spec=s, row=r), expected=expected))

    def ev(name, s, rows):
        out.append(dict(name=name, fn="evaluate", args=dict(spec=s, rows=rows),
                        expected=dict(ok=quality_learning.evaluate(s, rows))))

    def mon(name, s, d, rows, manual=False, snapshot=False):
        out.append(dict(name=name, fn="monitor",
                        args=dict(spec=s, decision=d, rows=rows, manual=manual, snapshot=snapshot),
                        expected=dict(ok=quality_learning.monitor(s, d, rows, manual, snapshot))))

    good = row("c1", "history", rev(1), findings=[finding(line=4), finding("b.py", 2)], defects=["d1"],
               review_seconds=3, without_seconds=1.25, reference="ref")
    obs("valid", spec(), good)
    for key, bad in [("rule", ""), ("rule", 3), ("protected", 1), ("revision", -1), ("revision", 1.0),
                     ("revision", True), ("policy", "A" * 64), ("evaluator", "a" * 63), ("min_holdout", 0),
                     ("min_holdout", True), ("min_review_seconds", -1), ("min_review_seconds", None),
                     ("max_loss_upper", 1.5), ("max_loss_upper", "1"), ("required_cases", ["a", "a"]),
                     ("required_cases", [" "]), ("required_cases", "x")]:
        obs("spec %s=%r" % (key, bad), spec(**{key: bad}), good)
    obs("spec list", [], good)
    for key, bad in [("case", " "), ("phase", "later"), ("rule", "other"), ("policy", E), ("evaluator", H),
                     ("revision", "x" * 40), ("revision", rev(1).upper()), ("revision", rev(1) + "a" * 24),
                     ("complete", 1), ("complete", False), ("findings", None), ("findings", [dict(rule="x")]),
                     ("findings", [finding(line=-1)]), ("findings", [finding(path=" ")]),
                     ("findings", [finding(line=1.0)]), ("reference", ""), ("seconds", None), ("seconds", -0.5),
                     ("full_seconds", True), ("without_seconds", "1"), ("review_seconds", -1),
                     ("defects", ["a", "b", "c"]), ("defects", "x"), ("covered", ["zz"]), ("covered", None),
                     ("escapes", [1]), ("escapes", ["e2", "e1"]), ("rule", "py.syntax")]:
        obs("row %s=%r" % (key, bad), spec(), dict(good, **{key: bad}))
    obs("row not dict", spec(), [])
    obs("row without optional", spec(), row("c2", "live", "c" * 64))
    obs("row covered", spec(), dict(good, defects=["d2", "d1"], covered=["d1"]))

    random.seed(7)
    s = spec(min_holdout=2, max_loss_upper=0.9)
    rows = []
    for i in range(12):
        phase = ["history", "holdout", "live"][i % 3]
        f = [finding(line=j) for j in range(random.randint(0, 3))]
        r = row("case%02d" % i, phase, rev(100 + i), findings=f, seconds=random.choice([1, 0.1, 2.75]),
                full_seconds=random.choice([3, 0.3, 7.125]))
        if random.random() < 0.8:
            r["defects"] = ["x%d" % k for k in range(random.randint(0, len(f)))]
            if random.random() < 0.5:
                r["review_seconds"] = random.choice([0, 1, 2.5, 0.1])
        if random.random() < 0.6:
            r["without_seconds"] = r["full_seconds"] - random.choice([0.1, 1, 0])
        rows.append(r)
    ev("random mix", s, rows)
    clean = [dict(r, defects=[], covered=[], escapes=[]) for r in rows]
    ev("all graded", s, clean)
    fp = [dict(r, findings=[finding()], defects=[], without_seconds=None, review_seconds=None) for r in rows]
    ev("false positives", s, fp)
    rv = [dict(r, findings=[finding()], defects=["d"], covered=["d"], review_seconds=0.75) for r in rows]
    ev("review avoided", spec(min_holdout=1), rv)
    ev("review floor", spec(min_review_seconds=100), rv)
    paired = [dict(r, findings=[finding()], defects=["d"], without_seconds=1, full_seconds=2, review_seconds=None,
                   covered=["d"]) for r in rows]
    ev("paired compute", spec(), paired)
    ev("no benefit", spec(), [dict(p, without_seconds=None) for p in paired])
    ev("protected", spec(protected=True), rows)
    ev("escape", spec(), [dict(clean[0], escapes=["e"])] + clean[1:])
    ev("ungraded", spec(), [dict(r, defects=None) for r in fp])
    ev("missing required", spec(required_cases=["nope"]), paired)
    ev("required by revision", spec(required_cases=[rev(100)]), paired)
    ev("missing history", spec(), [r for r in paired if r["phase"] != "history"])
    ev("insufficient holdout", spec(min_holdout=50), paired)
    ev("loss uncertain", spec(max_loss_upper=0.01), paired)
    ev("empty", spec(), [])
    ev("conflicting case", spec(), [paired[0], dict(paired[0], seconds=9)])
    ev("retry same case", spec(), [paired[0], copy.deepcopy(paired[0])] + paired[1:])
    ev("repeated source", spec(), [paired[0], dict(paired[3], revision=paired[0]["revision"])])
    ev("holdout leakage", spec(), [paired[0], dict(paired[1], revision=paired[0]["revision"])])
    ev("bad spec", spec(rule=""), rows)
    ev("bad row", spec(), rows + [dict(rows[0], case="zz", phase="nope")])
    ev("overflow", spec(), [dict(paired[0], seconds=1e308), dict(paired[1], seconds=1e308)])
    ev("fsum exactness", spec(), [dict(p, seconds=x, full_seconds=y, without_seconds=y * z)
                                  for p, x, y, z in zip(paired, [0.1] * 12, [1e16, 1, 1e-16] * 4, [0.3, 0.7] * 6)])
    ev("int seconds", spec(), [dict(p, seconds=2**60 + i, full_seconds=2**62, without_seconds=2**62 - 3)
                               for i, p in enumerate(paired)])
    ev("findings order", spec(), [dict(paired[0], findings=[finding("z.py", 9), finding("a.py", 1),
                                                           dict(finding(), extra="é")])])

    s2 = spec()
    decision = quality_learning.evaluate(s2, paired)
    assert decision["verdict"] == "retire", decision
    mon("manual", s2, decision, [], manual=True)
    mon("continue", s2, decision, paired, snapshot=True)
    mon("continue live", s2, decision, [dict(paired[0], phase="live", case="new", revision=rev(999))])
    mon("pending", s2, decision, [dict(paired[0], phase="live", case="new", revision=rev(999), defects=None, covered=[])])
    mon("missing evidence", s2, decision, paired[:3], snapshot=True)
    mon("missing evidence phase", s2, decision, paired[:3])
    mon("unique detection", s2, decision, [dict(paired[0], escapes=["boom", "a"])])
    mon("evidence changed", s2, decision, [dict(paired[0], seconds=99)])
    mon("not retire", s2, dict(decision, verdict="keep"), paired)
    mon("protected", spec(protected=True), decision, paired)
    mon("drift", spec(revision=4), decision, paired)
    mon("rule drift", s2, dict(decision, rule="other"), paired)
    mon("changed", s2, dict(decision, reason="other"), paired)
    mon("no binding", s2, {k: v for k, v in decision.items() if k != "binding"}, paired)
    mon("no proof", s2, {k: v for k, v in decision.items() if k != "proof"}, paired)
    mon("no metrics", s2, {k: v for k, v in decision.items() if k != "metrics"}, paired)
    mon("bad row", s2, decision, [dict(paired[0], phase="x")])
    mon("decision list", s2, [], paired)
    mon("decision none", s2, None, paired)
    mon("bad spec", spec(policy="x"), decision, paired)
    return out


def rep(unit, times, prefix="", suffix=""):
    """A large text, stored as a recipe: prefix + unit * times + suffix."""
    return dict(repeat=unit, times=times, prefix=prefix, suffix=suffix)


def expand(spec):
    """File maps in vectors: values are text or `rep(...)`; `"*count": n` adds n empty files."""
    files = {}
    for path, value in spec.items():
        if path == "*count":
            files.update({str(i): "" for i in range(value)})
        elif isinstance(value, dict):
            files[path] = value["prefix"] + value["repeat"] * value["times"] + value["suffix"]
        else:
            files[path] = value
    return files


def hexed(snap):
    return {k: v.hex() for k, v in snap.items()}


def inventory():
    out = []
    base = corpus.base_snapshot()
    out.append(dict(name="base", files=hexed(base), expected=quality_inventory.inventory(base)))
    for name in sorted(base):
        one = {name: base[name]}
        out.append(dict(name="only " + repr(name), files=hexed(one), expected=quality_inventory.inventory(one)))
    # Nesting past _DEEPEST is a gap; up to it, declarations are still read.
    for depth in (198, 199, 200, 5000):
        deep = {".eslintrc.json": ("{\"rules\": {\"semi\": \"error\"}, \"x\": " + "[" * depth + "]" * depth + "}\n").encode()}
        out.append(dict(name="deep %d" % depth, files=hexed(deep), expected=quality_inventory.inventory(deep)))
    for i, snap in enumerate(corpus.fuzz_snapshots(11, 60)):
        out.append(dict(name="fuzz %d" % i, files=hexed(snap), expected=quality_inventory.inventory(snap)))
    return out


AGENTS = """# Project
- package.json#/version = "1.2.3"
- package.json#/scripts/test = "vitest run"
- package.json#/private = true
- package.json#/count = 3.0
- package.json#/count = 3
- package.json#/flag = 1
- package.json#/missing = 1
- package.json#/list/1 = "b"
- package.json#/list/01 = "b"
- package.json#/a~1b = 2
- package.json#/a~2b = 2
- package.json#/big = 1e400
- package.json#/huge = 123e999999999999999999
* docs/conf.py:2 = version = "1.0"
+ docs/conf.py:9 = version = "1.0"
- docs/conf.py:3 = moved line
- docs/conf.py:999 = absent
- `package.json` version: 1.2.3
- package.json version: 1.2.4
- package.json fontFamily: "Inter"
- theme.json fontFamily: Inter
- missing.json#/x = 1
- bad.json#/x = 1
- dup.json#/a = 1
- ../escape.json#/x = 1
- package.json#/name = {"a": 1}
- package.json#/name = NaN
- package.json#/name = "unterminated
<!-- mw-fact: {"source": "package.json", "pointer": "/version", "equals": "1.2.3"} -->
<!-- mw-fact: {"source": "package.json", "line": 1, "equals": "{"} -->
<!-- mw-fact: {"source": "package.json", "line": 0, "equals": "{"} -->
<!-- mw-fact: {"source": "package.json", "pointer": "/version", "equals": "1.2.3", "extra": 1} -->
<!-- mw-fact: null -->
<!-- mw-fact: {"source": "package.json" -->
<!-- mw-fact: broken
prose that mentions nothing
```
- package.json#/version = "9.9.9"
```
<!-- mw-source: docs/conf.py -->
```python
version = "1.0"
```
<!-- mw-source: docs/conf.py -->
~~~
not in source
~~~
<!-- mw-source: ../x -->
<!-- mw-source: docs/conf.py -->
no fence here
<!-- mw-source: docs/conf.py -->
```

```
"""

PACKAGE_JSON = """{"name": "demo", "version": "1.2.3", "private": true, "count": 3, "flag": true,
"scripts": {"test": "vitest run"}, "list": ["a", "b"], "a/b": 2, "big": 1e400, "fontFamily": "Inter"}"""


def facts():
    out = []

    def case(name, files, coverage=None):
        cov = dict(coverage or {})
        found = guidance_facts.scan(expand(files), cov)
        out.append(dict(name=name, files=files, coverage=coverage or {}, expected=dict(findings=found, coverage=cov)))

    files = {
        "AGENTS.md": AGENTS,
        "package.json": PACKAGE_JSON,
        "docs/conf.py": "import x\r\nversion = \"1.0\"\r\nother\rmoved line\n",
        "theme.json": "{\"fontFamily\": \"Inter\"}",
        "bad.json": "{\"x\": 1,}",
        "dup.json": "{\"a\": 1, \"a\": 1}",
        "notes/guide.md": "<!-- mw-fact: {\"source\": \"theme.json\", \"pointer\": \"/fontFamily\", \"equals\": \"Inter\"} -->\n- theme.json#/fontFamily = \"x\"\n",
        "skills/x/notes.md": "- theme.json#/fontFamily = \"Inter\"\n",
        "plain.md": "- theme.json#/fontFamily = \"Inter\"\n",
        "CLAUDE.md": 5,
        "bad path/AGENTS.md": "- theme.json#/fontFamily = \"Inter\"\n",
    }
    case("main", files)
    case("existing coverage", {"AGENTS.md": "- theme.json#/fontFamily = \"Inter\"\n", "theme.json": files["theme.json"]},
         {"other": 1, "matched": 7})
    case("too many files", {"*count": guidance_facts.MAX_FILES + 1})
    case("long line", {"AGENTS.md": "- a.json#/x = \"" + "y" * 5000 + "\""})
    case("budget", {"AGENTS.md": rep("x", guidance_facts.MAX_GUIDANCE + 1)})
    many = "\n".join("- theme.json#/fontFamily = \"%d\"" % i for i in range(300))
    case("claims", {"AGENTS.md": many, "theme.json": files["theme.json"]})
    case("findings limit", {"AGENTS.md": many, "theme.json": files["theme.json"], "b/AGENTS.md": many})
    case("source limit", {"AGENTS.md": "- big.json#/x = 1\n- big.json#/x = 1", "big.json": rep("1,", 300000, "[", "1]")})
    case("deep", {"AGENTS.md": "- d.json#/a = 1", "d.json": "[" * 65 + "]" * 65})
    case("surrogate", {"AGENTS.md": "- s.json#/\\ud800 = \"\\udc00x\"", "s.json": "{\"\\ud800\": \"\\udc00x\"}"})
    rng = random.Random(21)
    for i in range(60):
        mutated = {k: corpus.mutate(v, rng, rng.randint(1, 30)) if isinstance(v, str) and rng.random() < 0.5 else v
                   for k, v in files.items()}
        case("fuzz %d" % i, mutated)
    case("decimal", {"AGENTS.md": "- n.json#/a = 1.50\n- n.json#/b = 2\n- n.json#/c = -0.0\n- n.json#/d = 1E+2",
                     "n.json": "{\"a\": 1.5, \"b\": 2.0, \"c\": 0, \"d\": 100}"})
    return out


def patterns():
    out = []

    def case(name, files):
        out.append(dict(name=name, files=files, expected=guidance_patterns.scan(expand(files))))

    agents = """# Guide
Always use subagents for every task.
You must spawn exactly 3 agents before each step.
Never run the deploy script.
Always run the deploy script.
Use the formatter on changed files before commit.
Use the formatter on changed files before commit.
Review every tool call before each step.
After each tool call, review the reviewer output.
Limit yourself to exactly 5 tool calls.
Stop after three turns and report.
If needed, always use subagents.
Always check the security policy.
1. **Always** delegate to an agent.
> Always use quotes.
    Always use indented code.
<!-- Always use comments
still comment -->
```
Always use fenced text.
```
@docs/extra.md
@docs/extra.md
@docs/missing.md
@../outside.md
!include rules/team.rules
@import `docs/loop.md`
"""
    files = {
        "AGENTS.md": agents,
        "docs/extra.md": "Always use subagents for every task.\n@../AGENTS.md\n",
        "docs/loop.md": "@loop.md\nAlways use the cache.\n",
        "rules/team.rules": "Never run the deploy script.\n",
        "sub/CLAUDE.md": "Always run the deploy script.\nUse the formatter on changed files before commit.\n",
        ".claude/CLAUDE.md": "Always run the deploy script.\n",
        "skills/millwright/SKILL.md": "---\nname: millwright\n---\nbody\n",
        ".claude/skills/millwright/SKILL.md": "---\nname: millwright\n---\nbody\n",
        ".agents/skills/millwright/SKILL.md": "---\nname: millwright\n---\nother\n",
        "skills/a/SKILL.md": "---\ndescription: x\nname: 'shared'\n---\n",
        "skills/b/SKILL.md": "---\r\nname: shared\r\n---\r\n",
        "skills/c/SKILL.md": "---\nname: shared\n---\n",
        "agents/runner.py": "FORCE_DELEGATION = True\nmax_tool_calls = 25\nfor call in tool_calls:\n    run_reviewer(call)\nrun_reviewer(x)\nrun_reviewer(x)\nfor i in range(3):\n    spawn_agent(i)\nconst reviewEveryCall: boolean = true;\nexport MAX_AGENT_TURNS=0\n",
        "src/hooks/use.ts": "for (const c of toolCalls) {\nawait reviewCall(c)\nlet maxReviewRounds = 3;\n",
        ".env/AGENTS.md": "Always run x.\n",
        "bad*path/AGENTS.md": "Always run x.\n",
        "notes.md": "Always use subagents for every task.\n",
        "prompts/x.md": "Always use subagents for every task.\n",
        "big/AGENTS.md": rep("x", guidance_patterns.MAX_FILE + 1),
        "wide/AGENTS.md": rep("\u00e9", guidance_patterns.MAX_FILE // 2 + 10),
        "num/AGENTS.md": 7,
        "long/AGENTS.md": "Always use " + "x" * 800 + "\nAlways use the long tool here now.\n",
    }
    case("main", files)
    case("too many", {"*count": guidance_patterns.MAX_FILES + 1})
    rows = "\n".join("Always use tool number %d now." % i for i in range(300))
    case("row limit", {"AGENTS.md": rows, "x/AGENTS.md": rows})
    rng = random.Random(22)
    plain = {k: v for k, v in files.items() if not isinstance(v, dict)}
    for i in range(60):
        case("fuzz %d" % i, {k: corpus.mutate(v, rng, rng.randint(1, 30)) if isinstance(v, str) and rng.random() < 0.5
                              else v for k, v in plain.items()})
    case("cycle", {"a/AGENTS.md": "@../b/AGENTS.md\n@self.md\n", "b/AGENTS.md": "@../a/AGENTS.md\n", "a/self.md": "@self.md\n"})
    case("budget", {"%02d/AGENTS.md" % i: rep("y", 200 << 10) for i in range(45)})
    return out


ENV_SCRIPT = (
    'cat >/dev/null; h=$(cd "$HOME" && pwd -P); c=$(pwd -P); '
    'printf \'{"tool": "%s|%s|%s|%s", "findings": []}\' "$([ "$h" = "$c" ] && echo same)" '
    '"$(ls -ld . | cut -c1-10)" "$(ls -A | wc -l | tr -d \' \')" "$(env | grep -v -e \'^HOME=\' -e \'^PWD=\' | sort | tr \'\\n\' \',\')"'
)

PACK_FILES = {"a.py": "x = 1\n", "b.pyw": "\ufeff\u00e9 = '\u2028\"\\\\'\n", "c.txt": "skip", "D.PYI": "\t\x00\x1f\n"}


def packs():
    out = []

    def call(name, fn, needs=None, **args):
        try:
            if fn == "run":
                files = {k: v.encode() for k, v in args["files"].items()}
                expected = dict(ok=quality_packs.run(args["pack"], files))
            else:
                expected = dict(ok=quality_packs.prove(args["pack"]))
        except Error as exc:
            expected = dict(error=exc.code, message=exc.message)
        out.append(dict(name=name, fn=fn, args=args, needs=needs, expected=expected))

    # Analyzer protocol faults: Python's _analyze with _command replaced by a shell script.
    original = quality_packs._command
    for name, command in [
        ("exit 3", ["/bin/sh", "-c", "cat >/dev/null; exit 3"]),
        ("signal", ["/bin/sh", "-c", "kill -9 $$"]),
        ("missing", ["/nonexistent/analyzer"]),
        ("empty", ["/bin/sh", "-c", "cat >/dev/null"]),
        ("echo input", ["/bin/sh", "-c", "cat"]),
        ("input", ["/bin/sh", "-c", "printf '{\"tool\": \"%s\", \"findings\": []}' \"$(cksum)\""]),
        ("environment", ["/bin/sh", "-c", ENV_SCRIPT]),
    ] + [
        ("output " + out, ["/bin/sh", "-c", "printf " + ("'" + out[4:] + "'" if out.startswith("fmt:") else "'%s' '" + out + "'")])
        for out in [
            "not json", "[]", "5", "{}", '{"tool": 1}', '{"tool": "t"}', '{"tool": "t", "findings": {}}',
            '{"tool": "t", "findings": []}', '{"tool": "t", "tool": "u", "findings": []}',
            '{"tool": "t", "findings": [[0, "py.syntax", 1], [0, "py.suppression", 1]]}',
            '{"tool": "t", "findings": [[0, "nope", 1]]}', '{"tool": "t", "findings": [[0, ["x"], 1]]}',
            '{"tool": "t", "findings": [[0, {}, 1]]}', '{"tool": "t", "findings": [[0, 7, 1]]}',
            '{"tool": "t", "findings": [[1, "py.syntax", 1]]}', '{"tool": "t", "findings": [[0, "py.syntax", 0]]}',
            '{"tool": "t", "findings": [[-1, "py.syntax", 1]]}', '{"tool": "t", "findings": [[true, "py.syntax", 1]]}',
            '{"tool": "t", "findings": [[0, "py.syntax", 1.0]]}', '{"tool": "t", "findings": [[0, "py.syntax"]]}',
            '{"tool": "t", "findings": [[0, "py.syntax", 1, 2]]}', '{"tool": "t", "findings": ["abc"]}',
            '{"tool": "t", "findings": ["ab"]}', '{"tool": "t", "findings": [{"a": 1, "b": 2, "c": 3}]}',
            '{"tool": "t", "findings": [5]}', '{"tool": "t", "findings": [null]}',
            '{"tool": "t", "findings": [[99999999999999999999999, "py.syntax", 1]]}',
            '{"tool": "t", "findings": [[0, "py.syntax", -99999999999999999999999]]}',
            '{"tool": "\\u00e9", "findings": []} ', 'fmt:\\357\\273\\277{"tool": "t", "findings": []}',
            'fmt:{"tool": "\\377", "findings": []}', 'fmt:{"tool": "\\355\\240\\200", "findings": []}',
            'fmt:{"tool": "\\355\\240", "findings": []}', 'fmt:\\376\\377\\000{\\000}',
            'fmt:\\000{', 'fmt:{\\000', 'fmt:\\000{\\000}', 'fmt:\\000\\000\\000{\\000\\000\\000}',
            'fmt:{\\000\\000\\000}\\000\\000\\000', 'fmt:\\377\\376\\000\\000{\\000\\000\\000}\\000\\000\\000',
            'fmt:\\000\\000\\376\\377\\000\\000\\000{\\000\\000\\000}', 'fmt:\\377\\376{\\000}',
            'fmt:\\377\\376{\\000}\\000', 'fmt:\\377\\376\\000\\330', 'fmt:\\000\\000\\330\\000',
            'fmt:\\000\\021\\000\\000', 'fmt:\\357\\273\\277\\357\\273\\277{}',
            '{"tool": "t", "findings": []} x',
            '{"tool": "t", "findings": [[0, "py.syntax", 1]], "findings": 1}',
        ]
    ]:
        quality_packs._command = lambda pack, command=command: command
        try:
            tool, found = quality_packs._analyze("python", {k: v.encode() for k, v in PACK_FILES.items()})
            expected = dict(ok=dict(tool=tool, findings=found))
            if any(0xD800 <= ord(c) <= 0xDFFF for c in tool):
                expected = dict(fallback=True)  # a lone surrogate: Rust defers to Python
        except Error as exc:
            expected = dict(error=exc.code, message=exc.message)
        out.append(dict(name=name, fn="analyze", args=dict(command=command, files=PACK_FILES), needs=None, expected=expected))
    quality_packs._command = original
    call("prove python", "prove", pack="python")
    call("prove ruby", "prove", needs="ruby", pack="ruby")
    call("prove nope", "prove", pack="nope")
    call("prove number", "prove", pack=5)
    call("run nope", "run", pack="go", files={})
    call("run none", "run", pack=None, files={})
    call("run python", "run", pack="python", files={
        "a.py": "def f(x=[]):\n    try: g()\n    except: pass\n",
        "b.pyi": "import subprocess\nsubprocess.call(cmd, shell=True)\n",
        "c.PY": "db.execute('select * from t where id = %s' % x)  # noqa\n",
        "d.txt": "not python",
        "e.py": "def (:\n",
        "f.py": "\ufeffx = 1  # type: ignore -- reason\n",
    })
    call("run python empty", "run", pack="python", files={"x.js": "1"})
    call("run ruby", "run", needs="ruby", pack="ruby", files={
        "Gemfile": "gem 'x'\n", "app.rb": "obj.send(name)\nItem.where(\"id = #{id}\")\n", "x.py": "1"})
    return out


def write(name, data):
    (HERE / name).write_text(json.dumps(data, ensure_ascii=False) + "\n")


def main():
    write("quality_learning.json", learning())
    write("quality_inventory.json", inventory())
    write("guidance_facts.json", facts())
    write("guidance_patterns.json", patterns())
    write("quality_packs.json", packs())
    write("toml.json", pylib.toml_vectors())
    write("text.json", pylib.text_vectors())


if __name__ == "__main__":
    main()
