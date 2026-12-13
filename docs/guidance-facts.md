# Checking facts in agent instructions

A project can record a factual claim alongside the exact evidence that supports it. The scanner compares instructions and source text from the same Git snapshot. Explicit declarations work in any `.md` file. Short assertions are recognized only in `AGENTS.md`, `CLAUDE.md`, `SKILL.md` and Markdown under a `skills/` directory at any depth. It performs no filesystem lookups, command execution or network access.

## Declaring evidence

Use one complete comment on its own line outside a fenced code block. Copy the lines inside this example without the surrounding fence.

```markdown
<!-- mw-fact: {"source":"package.json","pointer":"/version","equals":"1.4.2"} -->
<!-- mw-fact: {"source":"ui/theme.json","pointer":"/typography/body/fontFamily","equals":"Inter"} -->
<!-- mw-fact: {"source":"ui/style.css","line":17,"equals":"  font-family: Inter;"} -->
```

All file names start at the repository root, including references in nested instructions. Use slash-separated paths of up to 320 characters containing ASCII letters, digits, dots, underscores, pluses, hyphens and `@`. Absolute paths, empty components, `.` and `..` components are invalid.

- JSON pointers use RFC 6901 string syntax. For example, `/deps/@org~1widget` selects the key `@org/widget` under `deps`. Escape a literal tilde as `~0`. Array indexes start at zero. The empty pointer selects the entire document. Expected values must be JSON scalars. A boolean differs from a number. Duplicate object keys make the source ambiguous.
- Line numbers start at one. Compare a complete nonblank line including indentation, with the line terminator removed. If a mismatch has exactly one matching literal elsewhere in the same file, the finding identifies a move. The scanner never edits pointers automatically.
- Keep secrets out of declarations. Findings contain the instruction path, instruction line, referenced path and a fixed code and explanation. They omit the selector, expected value and actual contents. Invalid paths are never copied into the report.

## Check a copied example

Link to the source whenever possible. When another agent needs a literal configuration example, put an `mw-source` comment directly above a fenced block. The following block is itself checked against the [fact scanner](../engine/guidance_facts.py).

<!-- mw-source: engine/guidance_facts.py -->
```python
MAX_FILES = 32_768
MAX_GUIDANCE = 2_000_000
MAX_CLAIMS = 256
MAX_LINE = 4096
MAX_SOURCE = 512_000
MAX_READ = 4_000_000
```

View this page as Markdown to see the declaration. The syntax is `<!-- mw-source: engine/guidance_facts.py -->` on its own line. Use at least three backticks or tildes and close with the same character at least as many times. A match requires consecutive whole lines anywhere in the named file. Indentation and spaces count. Line endings and the final newline may differ. Moving an intact block within a file preserves the match. A blank, missing or unterminated block is invalid. Declarations inside ordinary fenced examples are ignored.

Inspect `repositories[NAME].summary.documentation` in `guidance audit`. The `declared` count includes malformed claims, `excerpts` counts source blocks attempted and `matched` counts all verified literals. Check limits and omissions first. Zero declarations give no evidence. A matching block can be in a comment, a different scope or an inactive configuration. Check effective settings and test behavior independently. Never execute an example merely because it matches.

Millwright's own CI runs the checker on its committed documentation through `scripts/quality_gate.py`. Drift fails that repository check. Other projects receive advisory findings through the existing inventory and audit. No file preamble, minimum comment count or documentation format is required.

## Recognized direct assertions

These whole-line forms also work, including Markdown bullets. Short assertions use JSON scalars on the right. A labelled version can also be an unquoted three-part version.

```markdown
- package.json version: 1.4.2
- ui/theme.json fontFamily: "Inter"
- ui/theme.json#/typography/body/fontFamily = "Inter"
- ui/style.css:17 = "  font-family: Inter;"
```

Use the explicit comment for strict syntax validation. The scanner ignores ambiguous prose and malformed shorthand. It does not infer the authoritative file from an isolated package name, font name or version. Fenced examples are excluded.

## Reviewing a finding

| Code | What to check |
| --- | --- |
| `stale_excerpt` | Compare the entire source block with the referenced revision. |
| `invalid_excerpt` | Check the source path and adjacent nonempty fenced block. |
| `stale_fact` | Compare the declaration with the current value. |
| `moved_fact` | Check the new line's context before changing the pointer. |
| `missing_fact_source` | Confirm that the path exists and that snapshot retrieval included the file. |
| `missing_fact_pointer` | Look for a renamed key, changed array or removed line. |
| `invalid_fact` | Correct the explicit declaration, path or selector. |
| `unreadable_fact_source` | Check JSON syntax, nesting and duplicate keys. |
| `fact_scan_limit` | Review incomplete coverage before relying on the result. |

The scanner bounds a call to 32,768 snapshot files, two million instruction characters, 256 claims, 4,096 characters per instruction line and four million source characters inspected across claims. A single source can contain up to 512,000 characters. JSON nesting and pointer depth are limited to 64. Retrieval can impose lower limits. An empty result only covers supported claims in the supplied snapshot.

Run the regression suite from the repository root.

```sh
PYTHONPATH=tests python3 -m unittest -v test_guidance_facts
```
