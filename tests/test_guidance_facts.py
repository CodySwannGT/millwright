"""Adversarial and positive checks of instruction claims against in-memory sources."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
try:
    import guidance_facts as facts
finally:
    sys.path.pop(0)


def declaration(source, expected, **selector):
    claim = dict(source=source, equals=expected, **selector)
    return "<!-- mw-fact: " + json.dumps(claim) + " -->"


class GuidanceFacts(unittest.TestCase):
    def test_snapshot_drift(self):
        original = {
            "AGENTS.md": "Current facts\n" + declaration("package.json", "1.3.5", pointer="/version"),
            "services/CLAUDE.md": declaration("src/ui.css", "  font-family: Sora;", line=2),
            ".agents/skills/branding/SKILL.md": 'theme.json#/tokens/0/family = "Sora"',
            "package.json": '{"version":"1.3.5"}',
            "src/ui.css": "body {\r\n  font-family: Sora;\r\n}\r\n",
            "theme.json": '{"tokens":[{"family":"Sora"}]}',
        }
        self.assertEqual(facts.scan(original), [])
        changed = dict(original)
        changed["src/ui.css"] = "\n" + original["src/ui.css"]
        changed["package.json"] = '{"version":"1.4.0"}'
        changed["theme.json"] = '{"tokens":[{"renamed":"Sora"}]}'
        findings = facts.scan(changed)
        self.assertEqual([(x["code"], x["path"], x["line"], x["source"]) for x in findings], [
            ("missing_fact_pointer", ".agents/skills/branding/SKILL.md", 1, "theme.json"),
            ("stale_fact", "AGENTS.md", 2, "package.json"),
            ("moved_fact", "services/CLAUDE.md", 1, "src/ui.css"),
        ])
        self.assertEqual(findings, facts.scan(dict(reversed(list(changed.items())))))
        self.assertEqual(facts.scan(original), [])

    def test_json_scalars_and_pointers(self):
        sources = {
            "AGENTS.md": "\n".join([
                'doc.json#/a~1b/~0 = 1.0',
                'doc.json#/a~1b/ = null',
                'doc.json#/array/0 = true',
                'doc.json#/array/01 = 12',
                'doc.json#/array/1 = false',
                'doc.json#/array/2 = 0',
                'doc.json#/decimal = 10.0000000000000001',
                'doc.json#/decimal = 10',
            ]),
            "doc.json": '{"a/b":{"~":1,"":null},"array":[true,0,false],"decimal":10.0000000000000001}',
        }
        self.assertEqual([(x["code"], x["line"]) for x in facts.scan(sources)], [
            ("missing_fact_pointer",4), ("stale_fact",5), ("stale_fact",6), ("stale_fact",8),
        ])

    def test_discovery_excludes_unattributed_prose_and_fenced_examples(self):
        facts_md = '''
The version might be 99.99.99. Use another font in the future.
- `package.json` version: 1.2.3
- ui/theme.json fontFamily: "Old Font"
- ui/style.css:1 = "body { color: red; }"
```markdown
package.json version: 2.3.4
<!-- mw-fact: invalid -->
```
~~~
missing.json#/key = false
~~~
'''
        findings = facts.scan({
            "plugins/skills/typography/reference.md": facts_md,
            "README.md": facts_md,
            "package.json": '{"version":"1.2.4"}',
            "ui/theme.json": '{"fontFamily":"New Font"}',
            "ui/style.css": "body { color: green; }",
        })
        self.assertEqual([(x["line"], x["code"]) for x in findings],
                         [(3, "stale_fact"), (4, "stale_fact"), (5, "stale_fact")])

    def test_never_echo_source_or_selector(self):
        instruction = "\n".join([
            declaration("missing.json", "secret", pointer="/private"),
            declaration("config.json", "secret", pointer="/private"),
            declaration("source.py", "secret", line=99),
            declaration("source.py", "secret", line=1),
        ])
        result = facts.scan({"AGENTS.md": instruction, "config.json": '{"private":"token"}',
                             "source.py": "token"})
        self.assertEqual([x["code"] for x in result],
                         ["missing_fact_source","stale_fact","missing_fact_pointer","stale_fact"])
        for forbidden in ("token","secret","private"):
            self.assertNotIn(forbidden, json.dumps(result))
        for item in result:
            self.assertEqual(set(item), {"path","line","source","detail","code"})

    def test_reject_invalid_input(self):
        for invalid in ("../outside", "/private", "x\\y", "a/./b", "a\nb", "https://host/x", 5):
            row = facts.scan({"CLAUDE.md": declaration(invalid, "private", line=1)})[0]
            self.assertEqual(row["code"], "invalid_fact")
            self.assertEqual(row["source"], "CLAUDE.md")
        for selector in (dict(line=True), dict(line=0), dict(line=-1), dict(pointer="/~2"),
                         dict(pointer="noSlash"), dict(pointer="/ok", line=2)):
            self.assertEqual(facts.scan({"AGENTS.md": declaration("a.json","value",**selector)})[0]["code"],
                             "invalid_fact")
        for text in ('{"k":1,"k":2}', '{"k":NaN}', '[[[[', "["*2000 + "]"*2000, "1e999999999999999999999999"):
            self.assertEqual(facts.scan({"AGENTS.md":"a.json#/k = 1","a.json":text})[0]["code"],
                             "unreadable_fact_source")

    def test_copied_configuration(self):
        claim = "<!-- mw-source: src/rules.ts -->\n"
        excerpt = "  methods: false,\n  classes: false,"
        doc = claim + "```ts\n" + excerpt + "\n```"
        files = {"SKILL.md":doc, "src/rules.ts":"  methods: true,\n  classes: true,"}
        self.assertEqual(facts.scan(files), [dict(code="stale_excerpt", path="SKILL.md",
            line=1, source="src/rules.ts", detail=facts._DETAILS["stale_excerpt"])])
        files["src/rules.ts"] = "new location\r\n" + excerpt.replace("\n", "\r\n")
        self.assertEqual(facts.scan(files), [])
        for bad in ("prefix" + excerpt, excerpt + " suffix", excerpt.upper(), excerpt.replace("\n", "\n\n")):
            self.assertEqual(facts.scan(dict(files, **{"src/rules.ts":bad}))[0]["code"], "stale_excerpt")

    def test_markdown_opt_in(self):
        doc = "missing.json#/x = true\n" + declaration("d.json", True, pointer="/x")
        block = "<!-- mw-source: cfg -->\n~~~\nprivate\n~~~~"
        files = {"README.md":doc, "wiki/a.MD":block, "d.json":'{"x":true}', "cfg":"private",
                 "docs/example.md":"````md\n" + block + "\n" + doc + "\n````", "note.txt":block}
        stats = {}
        self.assertEqual(facts.scan(files, stats), [])
        self.assertEqual(stats, dict(declared=2, matched=2, excerpts=1))
        del files["cfg"]
        files["d.json"] = '{"x":false}'
        result = facts.scan(files, stats)
        self.assertEqual(stats["matched"], 0)
        self.assertEqual([r["code"] for r in result], ["stale_fact", "missing_fact_source"])
        self.assertNotIn("private", json.dumps(result))

    def test_excerpt_rejections(self):
        marker = "<!-- mw-source: file -->"
        block = "\n```\nprivate\n```"
        for bad in ("../private", "/private", "a/./b", "https://private", "x#private", "a//b"):
            result = facts.scan({"docs/ref.md":marker.replace("file", bad) + block})
            self.assertEqual(result[0]["code"], "invalid_excerpt")
            self.assertNotIn("private", json.dumps(result))
        for tail in ("", "\n" + block, block[:-1], block.replace("private"," "), block[:-3]+"~~~"):
            self.assertEqual(facts.scan({"README.md":marker+tail})[0]["code"], "invalid_excerpt")
        self.assertEqual(facts.scan({"README.md":marker+block, "file":"x"*(facts.MAX_SOURCE+1)})[0]["code"],
                         "fact_scan_limit")

    def test_bounded(self):
        doc = "a.json#/version = 1"
        for files in [
            {"AGENTS.md": doc, "a.json":" "* (facts.MAX_SOURCE+1)},
            {"SKILL.md": "x"* (facts.MAX_LINE+1)},
            {"AGENTS.md": (doc+"\n") * 150, "a.json":" "*30000},
            {"AGENTS.md": (doc+"\n") * 5000},
        ]:
            result = facts.scan(files)
            self.assertEqual(result[-1]["code"], "fact_scan_limit")
            self.assertLessEqual(len(result), facts.MAX_CLAIMS+1)


if __name__ == "__main__":
    unittest.main()
