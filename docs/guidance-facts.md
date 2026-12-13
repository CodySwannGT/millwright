# Checking facts in agent instructions

A project can record a factual claim alongside the exact evidence that supports it. The scanner compares instructions and source text from the same Git snapshot. It reads `AGENTS.md`, `CLAUDE.md`, `SKILL.md` and Markdown under a `skills/` directory at any depth. It performs no filesystem lookups, command execution or network access.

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
