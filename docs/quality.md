# Project quality controls

A project can start from an empty baseline or adopt existing code. In both cases, specify the product requirements and choose the relevant [checks](packs.md). The trusted project policy controls enforcement. A lint file in a branch cannot switch the verifier off.

## Start a new project

The built-in greenfield example starts with no allowances for pre-existing findings. A new error blocks verification. Warnings are advisory unless the owner protects that rule.

```sh
millwright project create '{"id":"visits","policy":{"quality":{"packs":["python"],"protected":["py.dynamic-shell"]}}}'
millwright quality scan --project visits
```

For UI work, start from the product's requirements, including accessibility and any binding brand decisions. Render and test a representative screen. Reuse existing components when they fit. Extract shared patterns as the product reveals them. A design library is optional. The React pack can check accessible names without requiring a token library. A project can make a rule such as ui.raw-color blocking through the protected list when it owns a corresponding design commitment.

## Inspect and adopt existing work

After local setup, inspect a committed snapshot without loading project configuration, installing dependencies, contacting remotes or creating a checkout. Use an explicit repository root. The default revision is HEAD. Commit private inventory only to the appropriate private authority.

```sh
millwright quality inventory --path /absolute/repository --ref HEAD
millwright project adopt '{"id":"portal","repos":{"app":"/absolute/repository"},"policy":{"quality":{"packs":["react"],"protected":["ui.fixture-import"]}}}'
millwright record --kind quality_intake --id portal
millwright quality inventory --project portal
millwright quality guardrails --project portal
millwright quality scan --project portal
```

Adoption takes an inventory. Use [intake](intake.md) to find out whether an agent new to the project could run it and to write down what is missing.

Use the [guardrail report](guardrails.md) to see which needs the project has covered, whether anyone has seen each one work, and what to offer for the gaps that matter.

Adoption, refresh and indexing attach pinned file hashes, source locations, rule declarations, thresholds, exceptions, overrides, plugins, hooks and design-system leads to the project. Agents see a summary in their work context. The optional path inspection reads local Git objects only. It excludes links, binary content and known private paths. Uncommitted content needs separate inspection. Discovery is static and conservative. Counts include repeated declarations. Dynamic values, tooling defaults, installed hooks, external presets, job wiring and other gaps require independent proof. The [Lisa operation](ops.md#lisa-migration) checks retained inventory hashes before and after ownership transfer. Unknown configurations need review. The synthetic wrapper proofs do not qualify a real migration.

### Git paths with legacy encodings

Git stores path names as bytes. When a full path is not valid UTF-8, adoption and refresh retain it in the repository mirror and leave its content out of text indexing. Use `quality.inventory` for the exact revision and the list of skipped entries. For these names, `path` is null, `path_hex` contains the original path bytes as hexadecimal, and the reason is `non-UTF-8 path`. A readable name containing the literal character U+FFFD has a separate identity.

The text index is incomplete for that revision. With quality packs enabled, the controller defers the baseline scan and keeps any earlier baseline. No scan or training sample is credited for the partial tree. Any existing pins on archived files still have to match exactly. Refresh with a complete tree to resume baseline checks.

Workspaces and worker transfers require every Git path to be representable. `unsupported_path_encoding` stops a new checkout reservation. A project refresh invalidates an existing claim. Checkout also checks every pinned tree before adding the first worktree. Staging preserves the Git index when a legacy name exists only there. A returned change with an unrepresentable path is also refused, including an intermediate commit that introduced the name and later removed it. Review the original bytes with a byte-aware Git tool. An authorized repository maintainer can choose a distinct UTF-8 name, commit the change at the source and then refresh the project. Millwright does not rename the file or infer a character set.

## Enforce the ratchet

The baseline at adoption records finding counts by rule, path, diagnostic and trimmed source line. A line number shift does not create debt. A copy, a move to a different file or a change in the triggering line can create a new finding. Verification also intersects the allowances with those still present at the candidate's base. Refresh tightens the baseline. A clean-up cannot be spent to add a different violation. Syntax and protected rules always block. Treat a policy replacement or analyzer upgrade as a new evaluation and check the resulting baseline. After an evaluator change run ontology index for the project. When replacing policy, send the full reviewed policy through project policy with the current project revision and omit controller-owned quality_retired.

Use check edit for feedback, check plan for effective policy and check run for a pinned candidate. A protected scan runs each selected rule's good and bad controls, records scanner time, and attaches its report to verification. Use the quality scan ID to read the quality_scan record and its report hash with evidence. A successful scan RPC means measurement completed. Inspect blocking and counts for the quality verdict. A blocking result denies candidate verification. Retain checks for actual behavior as well. A lint-only project still needs explicit static_only policy.

Use [rule evaluation](quality-learning.md) to measure false positives and real catches and move an eligible rule into shadow with a reversible decision. No exception can confer release authority.

## Run a native checker

For a project-specific rule add a named entry under policy.quality.native. Provide an independently prepared, locally available image with an immutable digest, an absolute argv command, include and optional exclude patterns against repository-prefixed paths, a format and a cases map. Use an image that contains reviewed rules and dependencies. Keep the analyzer and its configuration outside candidate control. The template below requires a real image digest and the corresponding checker in that image.

```json
{
  "native": {
    "browser": {
      "image": "approved-checker@sha256:REPLACE_WITH_LOCAL_DIGEST",
      "argv": ["/opt/check/bin/eslint", "--no-config-lookup", "--config", "/opt/check/eslint.config.mjs", "--format", "json", "app"],
      "format": "eslint",
      "include": ["app/*.js"],
      "exclude": ["app/vendor/*"],
      "cases": {
        "no-debugger": {
          "path": "app/control.js",
          "good": "void 0;",
          "bad": "debugger;",
          "severity": "error",
          "message": "Remove the debugging statement."
        }
      }
    }
  }
}
```

Only selected files enter the network-disabled workload. Patterns use Python fnmatchcase, so a star can span directories. Every selected file must appear exactly once in the report. Empty input, parser failure, undeclared findings, missing files or failed paired controls prevent verification. Native jobs run on full scans and appear as pending on edit checks. Use eslint or rubocop JSON, or return a single JSON object in json mode with complete set to true and files containing path and findings arrays. Each finding needs rule and one-based line. JSON mode requires exit zero. The native linter formats also accept exit one with reported violations. See the real tabnanny workload in [test_quality.py](../tests/test_quality.py).

## Millwright itself

The installed `millwright quality-gate` reads a committed Millwright checkout with the Python and React packs and rejects errors without a debt allowance. The self-development command runs this gate on the built commit. Compatible installed controllers also enable these packs during ticket verification. The Linux workflow runs the installed gate on every checked revision.
