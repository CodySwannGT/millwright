"""Synthetic repository snapshots for the analyzer vectors. Invented content only."""

import random

ESLINT_JSON = """{
  "root": true,
  "extends": ["eslint:recommended", "./base.json", "plugin:react/recommended"],
  "plugins": ["react", "@typescript-eslint"],
  "rules": {
    "no-console": "off",
    "max-lines": ["error", 300],
    "complexity": ["warn", { "max": 12 }],
    "eqeqeq": 2,
    "no-unused-vars": 0,
    "quotes": ["error", "single"],
    "max-depth": [1, 4]
  },
  "overrides": [{ "files": ["*.test.ts"], "rules": { "no-magic-numbers": "off" } }],
  "ignorePatterns": ["dist/", "coverage/"],
  "settings": { "maxWarnings": 0, "level": "warn" }
}
"""

BASE_JSON = """{ "rules": { "semi": ["error", "always"], "max-params": ["warn", 4] }, "extends": "./missing" }"""

FLAT = """import js from "@eslint/js";
import react from "eslint-plugin-react";
import local from "./eslint-rules/index.js";
const shared = require("./shared");
export default [
  js.configs.recommended,
  ...react.configs.flat.recommended,
  { files: ["src/**/*.ts"], ignores: ["**/*.gen.ts"],
    plugins: { react, local },
    rules: { "local/no-thing": "error", "max-lines-per-function": ["warn", { max: 80 }], "no-debugger": "warn" } },
  { rules: tseslint.rules["strict"] },
];
const MAX_COMPLEXITY = 15;
let threshold = 0.5;
"""

PACKAGE = """{
  "name": "demo",
  "scripts": {
    "lint": "eslint . --max-warnings=0",
    "format": "prettier --check .",
    "test": "vitest run --coverage",
    "prepare": "husky install",
    "build": "tsc -p .",
    "quality": "npm run lint && npm run typecheck || true"
  },
  "devDependencies": { "eslint": "^9", "eslint-plugin-react": "^7", "prettier": "^3", "left-pad": "1" },
  "lint-staged": { "*.ts": ["eslint --fix", "prettier --write"] },
  "jest": { "coverageThreshold": { "global": { "branches": 80, "lines": 90.5 } } }
}
"""

RUBOCOP = """inherit_from:
  - .rubocop_todo.yml
  - config/shared.yml
require:
  - rubocop-rails
plugins: [rubocop-performance, rubocop-rspec]
AllCops:
  NewCops: enable
  TargetRubyVersion: 3.2
  Exclude:
    - 'db/schema.rb'
    - 'vendor/**/*'
defaults: &defaults
  Enabled: true
Metrics/AbcSize:
  Max: 20
  Enabled: false
Metrics/MethodLength:
  <<: *defaults
  Max: 15 # long
Style/Documentation:
  Enabled: false
Layout/LineLength:
  Max: ١٢٠
  AllowedPatterns: ['^ *#']
Rails/SkipsModelValidations:
  AllowedMethods: [touch]
  Severity: warning
"""

RUBOCOP_TODO = """# auto generated
Lint/UselessAssignment:
  Exclude:
    - 'app/models/user.rb'
Naming/VariableNumber:
  Enabled: false
"""

PYPROJECT = """[project]
name = "demo"
version = "1.0"

[tool.ruff]
line-length = 100
select = ["E", "F", "B"]
extend-ignore = ["E501"]  # long lines

[tool.ruff.lint.per-file-ignores]
"tests/*" = ["S101", "PLR2004"]

[tool.coverage.report]
fail_under = 92.5
exclude_lines = ["pragma: no cover"]

[tool.mypy]
strict = true
warn_unused_ignores = true
disallow_untyped_defs = 1

[tool.black]
skip-string-normalization = false
"""

BAD_TOML = """[tool.ruff]
select = ["E",
ignore = 5
"""

SETUP_CFG = """[metadata]
name = demo

[flake8]
max-line-length = 120
extend-ignore =
    E203,
    W503
exclude = .git,build
max-complexity = 10

[coverage:report]
fail_under = 85
"""

WORKFLOW = """name: ci
on: [push]
jobs:
  lint:
    runs-on: ubuntu-latest
    continue-on-error: true
    steps:
      - uses: actions/checkout@v4
      - uses: ./.github/actions/setup
      - name: Lint
        run: npm run lint -- --max-warnings 10
      - run: npx eslint . || true
      - run: ruff check --fail-under=9.5 ${{ matrix.dir }}
      - run: sg scan
      - run: bundle exec rubocop --skip-checks
"""

ACTION = """name: setup
runs:
  using: composite
  steps:
    - run: npm ci
      shell: bash
"""

HUSKY = """#!/bin/sh
. "$(dirname "$0")/_/husky.sh"
npx lint-staged
npm run typecheck || :
git commit --no-verify
"""

LEFTHOOK = """pre-commit:
  parallel: true
  commands:
    lint:
      run: npx eslint {staged_files}
    format:
      run: npx prettier --check {staged_files}
      skip: merge
"""

IGNORE = """# generated
dist/
coverage/
!keep.js
  // comment
*.min.js
"""

SOURCE_TS = """import x from './x';
// eslint-disable-next-line no-console, no-alert -- debugging aid
console.log(x);
/* eslint-disable */
// @ts-ignore
const y: number = 'a';
// @ts-expect-error: legacy
// biome-ignore lint/style/noVar: reason
var z = 1; // prettier-ignore
/* istanbul ignore next */
// oxlint-disable-next-line eqeqeq
// eslint no-shadow: 2
// stylelint-disable-line
// NOSONAR
// nolint:errcheck
"""

SOURCE_PY = """import os  # noqa: F401
x = 1  # type: ignore[assignment]
y = 2  # pylint: disable=invalid-name,too-many-args
def f():  # pragma: no cover
    pass  # nosec
# fmt: off
z = [1,2]
# fmt: on
# ruff: noqa: E501
# isort: skip
# pyright: ignore[reportGeneralTypeIssues]
w = 3  # flake8: noqa
"""

SOURCE_RB = """# rubocop:disable Metrics/AbcSize, Style/Foo -- legacy
def x; end
# rubocop:enable Metrics/AbcSize
# standard:disable Lint/Debugger
# brakeman:ignore SQL
# :nocov:
"""

SOURCE_RS = """#[allow(dead_code, clippy::too_many_arguments)]
fn f() {}
#[allow(unused)]
"""

SOURCE_JAVA = """@SuppressWarnings("unchecked")
class A {}
// CHECKSTYLE:OFF
// noinspection SpellCheckingInspection
@Suppress("MagicNumber", "LongMethod")
"""

SOURCE_SQL = """-- sqlfluff:disable
select 1;
-- noqa
"""

SCRIPT = """#!/usr/bin/env bash
set -e
eslint --max-warnings=0 src
sg  scan
coverage report --fail-under 90
mypy --strict . || true
MAX_WARNINGS=5
"""

GEMFILE = """source "https://rubygems.org"
gem "rails"
group :development do
  gem "rubocop", require: false
  gem "rubocop-rails"
  gem 'brakeman'
  gem "simplecov", "~> 0.22"
end
"""

GEMFILE_LOCK = """GEM
  specs:
    rubocop (1.60.0)
    rubocop-ast (1.30.0)
    reek (6.1)
"""

LISA = """{
  "gates": { "pushGate": { "coverage": 80, "lint": true }, "maxWarnings": 0 },
  "other": { "ignored": 1 },
  "quality": { "thresholds": { "complexity": 10 } }
}
"""

THRESHOLDS = """{ "coverage": { "lines": 85, "branches": 70.5 }, "duplication": 3, "name": "x" }"""

AUDIT = """{
  "exceptions": [
    ["no-eval", "src/legacy.js", 2],
    ["max-lines", "src/big.ts"]
  ],
  "suppressions": { "rule": "no-console", "ruleId": "max-depth" }
}
"""

SGCONFIG = """ruleDirs:
  - rules
utilDirs: [utils]
testConfigs:
  - testDir: tests
"""

SG_RULE = """id: no-console-log
language: typescript
rule:
  pattern: console.log($A)
fix: ''
severity: warning
"""

GOLANGCI = """linters:
  enable:
    - errcheck
    - govet
  disable:
    - lll
linters-settings:
  gocyclo:
    min-complexity: 15
issues:
  exclude-rules:
    - path: _test.go
      linters: [errcheck]
"""

TSCONFIG = """{
  // comment
  "extends": "./tsconfig.base.json",
  "compilerOptions": { "strict": true, "noImplicitAny": true, "maxNodeModuleJsDepth": 2, },
  "exclude": ["node_modules"]
}
"""

TSBASE = """{ "compilerOptions": { "strictNullChecks": true, "target": "es2022" } }"""

PRETTIERRC = """semi: false
singleQuote: true
printWidth: 100
overrides:
  - files: "*.md"
"""

EDITORCONFIG = """root = true
[*]
indent_style = space
max_line_length = 100
[*.md]
trim_trailing_whitespace = false
"""

COVERAGERC = """[run]
branch = True
omit =
    */tests/*
[report]
fail_under = 90
exclude_lines =
    pragma: no cover
"""

ESLINT_PLUGIN_RULE = """module.exports = { meta: { type: "problem" }, create() { return {}; } };
"""

ESLINT_PLUGIN_INDEX = """module.exports = { rules: { "no-foo": require("./lib/rules/no-foo") } };
"""

COP = """module RuboCop
  module Cop
    module MyDept
      class SomeCop < Base
      end
    end
  end
end
"""

ESLINTRC_JS = """const base = require('./base.json');
module.exports = {
  extends: ['airbnb', './missing-config'],
  plugins: ['import'],
  rules: { 'import/no-cycle': ['error', { maxDepth: 3 }], ...base.rules },
  env: { node: true },
};
"""

MARKDOWNLINT = """{ "MD013": { "line_length": 120 }, "MD033": false, "default": true }"""

STYLELINT = """extends:
  - stylelint-config-standard
rules:
  color-no-invalid-hex: true
  max-nesting-depth: 3
  selector-max-id: 0
"""

HADOLINT = """ignored:
  - DL3008
failure-threshold: warning
"""

PRECOMMIT = """repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.4.0
    hooks:
      - id: ruff
        args: [--fix, --exit-non-zero-on-fix]
      - id: ruff-format
  - repo: local
    hooks:
      - id: mypy
        entry: mypy
        language: system
"""

CSPELL = """{ "words": ["millwright"], "ignorePaths": ["dist"], "flagWords": [] }"""

KNIP = """export default { ignore: ['scripts/**'], ignoreDependencies: ['left-pad'], entry: ['src/index.ts'] };"""

def base_snapshot():
    files = {
        ".eslintrc.json": ESLINT_JSON,
        "base.json": BASE_JSON,
        "eslint.config.mjs": FLAT,
        "eslint-rules/index.js": "module.exports = {};\n",
        "shared.js": "module.exports = {};\n",
        "package.json": PACKAGE,
        ".rubocop.yml": RUBOCOP,
        ".rubocop_todo.yml": RUBOCOP_TODO,
        "config/shared.yml": "Style/StringLiterals:\n  EnforcedStyle: double_quotes\n",
        "pyproject.toml": PYPROJECT,
        "tools/broken/pyproject.toml": BAD_TOML,
        "setup.cfg": SETUP_CFG,
        ".github/workflows/ci.yml": WORKFLOW,
        ".github/actions/setup/action.yml": ACTION,
        ".husky/pre-commit": HUSKY,
        "lefthook.yml": LEFTHOOK,
        ".eslintignore": IGNORE,
        "src/app.ts": SOURCE_TS,
        "src/tool.py": SOURCE_PY,
        "app/models/user.rb": SOURCE_RB,
        "src/lib.rs": SOURCE_RS,
        "src/A.java": SOURCE_JAVA,
        "db/q.sql": SOURCE_SQL,
        "scripts/check.sh": SCRIPT,
        "scripts/readme.sh": "echo hello\n",
        "Gemfile": GEMFILE,
        "Gemfile.lock": GEMFILE_LOCK,
        ".lisa.config.json": LISA,
        "quality/thresholds.json": THRESHOLDS,
        ".audit-exceptions.json": AUDIT,
        "sgconfig.yml": SGCONFIG,
        "rules/no-console-log.yml": SG_RULE,
        ".golangci.yml": GOLANGCI,
        "tsconfig.json": TSCONFIG,
        "tsconfig.base.json": TSBASE,
        ".prettierrc": PRETTIERRC,
        ".editorconfig": EDITORCONFIG,
        ".coveragerc": COVERAGERC,
        "packages/eslint-plugin-local/lib/rules/no-foo.js": ESLINT_PLUGIN_RULE,
        "packages/eslint-plugin-local/index.js": ESLINT_PLUGIN_INDEX,
        "lib/rubocop/cop/my_dept/some_cop.rb": COP,
        "lint-rules/no-bar.ts": "export const x = 1;\n",
        ".eslintrc.js": ESLINTRC_JS,
        ".markdownlint.json": MARKDOWNLINT,
        ".stylelintrc.yml": STYLELINT,
        ".hadolint.yaml": HADOLINT,
        ".pre-commit-config.yaml": PRECOMMIT,
        "cspell.json": CSPELL,
        "knip.config.ts": KNIP,
        "config/local.eslintrc.json": '{ "rules": { "no-var": "error" } }',
        ".env": "TOKEN=1\n",
        "config/secrets.yml": "x: 1\n",
        "keys/server.pem": "pem\n",
        "README.md": "# demo\n",
        "src/plain.ts": "export const a = 1;\n",
        "src/empty-quality.json": "",
        "checks/empty.yml": "",
    }
    snap = {k: v.encode() for k, v in files.items()}
    snap["quality/binary.json"] = b'{"a": 1}\x00\x01'
    snap["quality/latin1.yml"] = "max: 5 caf\xe9\n".encode("latin-1")
    snap["quality/bom.json"] = b'\xef\xbb\xbf{"maxWarnings": 3}'
    snap["src/nfd.ts"] = "// eslint-disable-next-line caf\u0065\u0301-rule\nlet a\u0301 = 1; // NOSONAR\n".encode()
    snap["/abs/path.json"] = b"{}"
    snap["a/../escape.json"] = b"{}"
    snap[""] = b"x"
    snap["nul\x00name.json"] = b"{}"
    return snap


ALPHABET = list("abcxyz019 :=,.-_\"'[]{}()#/*!\n\t") + ["\u00e9", "\u0663", "\u0301", "\x1c", "\u2028", "max", "off",
                                                       "rules", "eslint-disable", "noqa", "@ts-ignore", "//", "...",
                                                       "Max: 3", "- ", "  ", "\r\n", "extends", "./base"]


def mutate(text, rng, n):
    chars = list(text)
    for _ in range(n):
        op = rng.random()
        i = rng.randrange(len(chars) + 1)
        if op < 0.5:
            chars.insert(i, rng.choice(ALPHABET))
        elif op < 0.8 and chars:
            del chars[min(i, len(chars) - 1)]
        elif chars:
            j = rng.randrange(len(chars))
            chars[min(i, len(chars) - 1)], chars[j] = chars[j], chars[min(i, len(chars) - 1)]
    return "".join(chars)


def fuzz_snapshots(seed, count, size=8):
    rng = random.Random(seed)
    base = {k: v for k, v in base_snapshot().items() if k and not k.startswith("/") and ".." not in k}
    names = sorted(base)
    out = []
    for _ in range(count):
        snap = {}
        for name in rng.sample(names, size):
            try:
                text = base[name].decode()
            except UnicodeDecodeError:
                snap[name] = base[name]
                continue
            snap[name] = mutate(text, rng, rng.randint(1, 12)).encode()
        out.append(snap)
    return out
