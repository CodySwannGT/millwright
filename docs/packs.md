# Opt-in source checks

Choose a pack when its findings are relevant to the project. The controller reads pinned source bytes and runs parsers from its own installation. It does not install a product's dependencies, import the product, execute lint configuration or run test files to produce a finding. Existing project-native checks can still run separately inside the project's authorized sandbox.

## Inspect and enable

```sh
millwright quality packs
millwright quality prove --pack python
millwright quality prove --pack react
millwright quality prove --pack ruby
```

The first command lists the rule IDs and default severities. Each proof runs every rule in that pack against two synthetic files. One contains the issue and must trigger exactly that rule. The other preserves a nearby valid case and must be clean. The result includes source hashes, parser version, file, line, message and severity. These small controls establish that the analyzer runs and distinguishes specific inputs. They cannot establish coverage of a production system.

Set the project's `policy.quality` at creation or adoption. For example, a mixed Python and browser project could use this policy.

```json
{
  "quality": {
    "packs": ["python", "react"],
    "protected": ["py.dynamic-shell"],
    "advisory": ["ui.icon-label"]
  }
}
```

```sh
millwright quality scan --project visits
millwright quality inventory --project visits
```

A protected rule blocks even on inherited findings. Normally existing findings on adopted code are recorded as debt, additional errors block, and warnings stay advisory. A suppressed native linter diagnostic does not switch off these checks. The suppression rules check only whether an explanation is present. Review whether the explanation is valid. Use [evidence-based review](quality-learning.md) when a rule loses value.

## What the packs observe

### Python

The Python pack uses the controller's CPython AST, compiler and tokenizer on UTF-8 Python files. Compilation checks syntax without running bytecode.

| Rule | Trigger and interpretation |
| --- | --- |
| `py.syntax` | Parse or compile failure under the selected interpreter. |
| `py.mutable-default` | A list, set, dictionary or comprehension in a default evaluated at function definition time. State may leak across calls. A default that is copied before modification can be harmless. |
| `py.dynamic-shell` | A nonliteral command reaches a recognized subprocess call with an explicit true shell flag. Plain argv execution is accepted. |
| `py.sql-value` | Inline formatting in a likely query value slot passed to execute, executemany or executescript. Bound values are accepted. Identifier construction needs separate validation. |
| `py.silent-exception` | A bare handler or broad Exception or BaseException handler with only pass. Check that a failure cannot lose promised work. |
| `py.suppression` | A recognized ignore, disable, noqa or nosec comment lacks a trailing explanation introduced by `--` or a second `#`. |

### TypeScript and React

The `react` pack uses Node and the Babel parser bundled with the controller's pinned Playwright dependency. The adapter passes a synthetic filename based on the extension and ignores candidate configuration. Keep the locked Playwright bundle with the release. Re-run proof when upgrading it. This pack parses JS, JSX, TS and TSX, including module-specific extensions. It does not type-check a module graph or render the UI.

| Rule | Trigger and interpretation |
| --- | --- |
| `ui.syntax` | The installed parser rejected this file. Check the project's syntax dialect and extension. |
| `ui.view-hook` | Hook-shaped calls in files named View, files ending in .view or -view, and files in views directories. Use only for projects separating presentation from hook logic. |
| `ui.nested-component` | A named capitalized JSX component declared inside another component. A new component identity on each render can reset state. Ordinary lower-case render helpers are left alone. |
| `ui.icon-label` | An icon-only button, pressable or touchable control lacks a visible name or recognized label. Spread props are uncertain and are skipped. Verify accessibility in the running product. |
| `ui.raw-color` | A literal color in a JSX style object or a raw hex utility class outside shared UI, theme, token and design-system directories. |
| `ui.native-boundary` | Imported rendering primitives from React Native outside those shared layers. Type-only imports are allowed. |
| `ui.fixture-import` | A runtime static import of fixture modules. Test and story paths and type-only imports are allowed. |
| `ui.suppression` | A recognized TypeScript, ESLint or Oxlint suppression comment lacks a reason after `:` or `--`. |

### Ruby

The Ruby pack uses Ruby with its standard Ripper and JSON libraries. It handles Ruby files, Rake tasks, gemspecs, Rack scripts and conventional Gemfile and Rakefile inputs. It does not invoke Bundler or load application extensions.

| Rule | Trigger and interpretation |
| --- | --- |
| `rb.syntax` | The installed Ruby parser rejected the source. |
| `rb.dynamic-send` | The first argument to send, public_send or __send__ is computed. A plain string, bare symbol or quoted static symbol is accepted. Check that any dynamic selection is authorized. Unrelated APIs with the same name can produce warnings. |
| `rb.sql-value` | String interpolation or simple dynamic concatenation in a recognized SQL-facing call. Query arrays with separately bound values and structured predicates are allowed. |
| `rb.unfiltered-params` | Explicit request parameter chains use permit! or an unsafe hash conversion. Prefer a named selection of supported fields. |
| `rb.unscoped-skip` | A skipped before-action callback has no visible action filter or condition. Review broad exemptions. |
| `rb.direct-write` | Single-record column writes bypass normal validation or callbacks in common ORM conventions. |
| `rb.suppression` | A RuboCop disable or todo directive lacks a reason after `--` or a second `#`. |

## Reproducibility and limits

Use trusted interpreters on an absolute tool path. A missing binary, missing controller parser bundle, abnormal analyzer exit, timeout or unsupported encoding is a failed assessment. An unavailable pack never produces a successful empty scan. Input limits are 12,000 matching files, 4 MiB per file and 64 MiB per pack. Each parser process runs in a blank temporary directory with a minimal environment and a 45-second limit. This is a static analysis boundary. Keep untrusted work behind the normal isolation policy.

```sh
PYTHONPATH=tests python3 -B -m unittest -v test_quality_packs
```

The tests require all three toolchains. They cover comment and string lookalikes, safe bindings, scoped callbacks, aliases, type-only imports, design-system exceptions, unavailable tools and executable-file sentinels. The parser checks cannot infer all aliases, dynamically assembled statements, user intent or rendered behavior. Pair them with protected integration tests where an error matters.
